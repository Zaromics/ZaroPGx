#!/usr/bin/env python3
"""
GATK API wrapper service. This provides an HTTP API that makes appropriate
calls to the GATK container.
"""

import os
import json
import logging
import logging.handlers
import tempfile
import subprocess
import requests
import threading
import uuid
import time
import sys
import platform
import psutil
import shutil
import traceback
import re  # Add regex module for header parsing
import random
import hashlib  # keys the derived GRCh37 position list on the GRCh38 one
import gzip  # bgzipped VCF headers -- see detect_reference()
from typing import List, Dict, Optional, Any
import asyncio

import uvicorn
from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from starlette.background import BackgroundTask
from starlette.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

# Import shared workflow client for integration
sys.path.append('/job-client')
from job_client import JobClient, create_job_client  # pyright: ignore[reportMissingImports]
try:
    from shared_input import SharedInputRefused, link_shared_input  # pyright: ignore[reportMissingImports]
except ModuleNotFoundError:  # pragma: no cover - the out-of-container path (tests)
    from app.utils.shared_input import SharedInputRefused, link_shared_input
# The FASTQ platform detector. ONE implementation, two import paths, because this
# module is loaded two ways: inside the image, where Dockerfile.gatk-api copies the
# file in beside it, and out of the container by the test suite, which execs this
# source from a checkout where the canonical copy is importable as a package module.
# The app imports that same canonical copy to make the same decision before the
# upload starts, so the pre-upload plan cannot promise an alignment this endpoint
# then refuses. A second copy of the logic is what this try/except exists to avoid.
try:
    from fastq_platform import (  # pyright: ignore[reportMissingImports]
        SHORT_READ_PLATFORMS,
        detect_fastq_platform,
    )
except ModuleNotFoundError:  # pragma: no cover - the out-of-container path
    from app.api.utils.fastq_platform import (
        SHORT_READ_PLATFORMS,
        detect_fastq_platform,
    )
# The chip-export reader, same two-path import and same reason: the app plans the upload
# from this module and this endpoint converts with it, so one copy decides both.
try:
    import consumer_array  # pyright: ignore[reportMissingImports]
except ModuleNotFoundError:  # pragma: no cover - the out-of-container path
    from app.api.utils import consumer_array
# The liftover chain's pinned SHA-256 and its check, shared with the mtDNA service
# the same way (Dockerfile.gatk-api copies the file in beside this one).
try:
    from liftover_chain import (  # pyright: ignore[reportMissingImports]
        CHAIN_SHA256,
        REVERSE_CHAIN_SHA256,
        PHARMCAT_POSITIONS_SHA256,
        chain_mismatch,
        pinned_mismatch,
    )
except ModuleNotFoundError:  # pragma: no cover - the out-of-container path
    from app.utils.liftover_chain import (
        CHAIN_SHA256,
        REVERSE_CHAIN_SHA256,
        PHARMCAT_POSITIONS_SHA256,
        chain_mismatch,
        pinned_mismatch,
    )

# Configuration. Read before logging is configured because the progress-log handler
# below writes into DATA_DIR.
GATK_CONTAINER = os.environ.get('GATK_CONTAINER', 'gatk')
DATA_DIR = os.environ.get('DATA_DIR', '/data')
TEMP_DIR = os.environ.get('TMPDIR', '/tmp/gatk_temp')
REFERENCE_DIR = os.environ.get('REFERENCE_DIR', '/reference')
MAX_MEMORY = os.environ.get('MAX_MEMORY', '20g')  # Default to 20g per NIH recommendation

# Create directories
os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(os.path.join(DATA_DIR, 'uploads'), exist_ok=True)
os.makedirs(os.path.join(DATA_DIR, 'results'), exist_ok=True)
os.makedirs(TEMP_DIR, exist_ok=True)

# --------------------------------------------------------------------------
# Bounded logging (BACKLOG 252). Same block, same values, same failure
# behaviour in every ZaroPGx sidecar: docker/nextflow/runner.py,
# docker/pharmcat/pharmcat.py, docker/pypgx/pypgx_wrapper.py and
# docker/zarohla/app.py. tests/test_log_rotation_252.py pins all five against
# one rule, so an edit here that is not made there fails the suite.
#
# It is duplicated rather than imported: these are five separate images. The
# repo does have a mechanism for sharing a pure-Python module into all of them
# (every Dockerfile does `COPY app/utils/job_client.py /job-client/`), but the
# logging block runs at the very top of each module, before sys.path is
# extended, so a shared import would have to be bootstrapped by hand -- more
# moving parts than the ~20 lines it would save, across five images that would
# all need rebuilding to pick it up.
#
# The progress log lives on the ./data bind mount shared with the app
# container, so an unrotated handler there grows without limit and takes the
# host filesystem with it. 10 MiB x 5 backups caps each destination at 60 MiB.
# That is deliberately generous rather than frugal: a whole-genome run at this
# service's DEBUG level produces a lot of lines, the volume it shares is
# already holding tens of gigabytes of BAM/CRAM, and the failures these logs
# exist to explain are diagnosed hours after the fact. The item is about
# *unbounded* growth, not about saving 40 MiB.
LOG_MAX_BYTES = 10 * 1024 * 1024
LOG_BACKUP_COUNT = 5

# (path, error) for every destination that could not be opened. Reported by
# _warn_about_unopened_logs() once `logger` exists -- the failure is loud, but
# it is not fatal.
_log_file_errors = []


def _bounded_file_handler(path):
    """Return a size-capped handler for `path`, or None if it cannot be opened.

    A log destination that is missing or read-only must not take the service down at
    import time. The handler is not the job: if /data really is unmounted, the first
    read or write of actual pipeline data fails with an error that names the real
    operation, whereas raising here reports the wrong cause -- and does it before
    `logger` exists, so nothing in the container ever says why it died. Degrading
    keeps stdout carrying the full stream for `docker logs`, and the caller warns.
    """
    try:
        return logging.handlers.RotatingFileHandler(
            path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT
        )
    except OSError as exc:
        _log_file_errors.append((path, exc))
        return None


def _warn_about_unopened_logs(log):
    """Say loudly, once logging works, which destinations were skipped."""
    for path, exc in _log_file_errors:
        log.warning(
            "Could not open log file %s (%s) - logging to console only. If that path "
            "is on /data, the shared volume is not mounted and the main app will not "
            "see this service's progress; stdout still carries the full stream.",
            path,
            exc,
        )


# Set up more verbose logging with both file and console handlers
_log_handlers = [logging.StreamHandler(sys.stdout)]
_log_handlers.extend(
    handler
    for handler in (
        _bounded_file_handler('/var/log/gatk_api.log'),
        # Progress log accessible to main app
        _bounded_file_handler(os.path.join(DATA_DIR, 'gatk_progress.log')),
    )
    if handler is not None
)

logging.basicConfig(
    level=logging.DEBUG,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=_log_handlers
)

logger = logging.getLogger(__name__)
_warn_about_unopened_logs(logger)
logger.info("Starting GATK API service with enhanced debugging")
logger.info(f"Data directories ready: DATA_DIR={DATA_DIR}, TEMP_DIR={TEMP_DIR}")

# Initialize FastAPI app
app = FastAPI(
    title="GATK API Wrapper",
    description="REST API wrapper around GATK for the ZaroPGx pipeline",
    version="0.4.7"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Store startup time
app_start_time = time.time()

def _version_from(cmd: list, pattern: str) -> str:
    """The first group of ``pattern`` in ``cmd``'s output, or "unknown"."""
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except Exception:
        return "unknown"
    found = re.search(pattern, (result.stdout or "") + (result.stderr or ""), re.M)
    return found.group(1) if found else "unknown"


# Write version manifest at startup. The components are the libraries inside GATK
# that do some of its work here (Picard's LiftoverVcf, FastqToSam and
# CreateSequenceDictionary; HTSJDK reads and writes the files) and the htslib tools
# this service runs beside it; the report credits each at the version found here.
try:
    versions_dir = os.path.join(DATA_DIR, "versions")
    os.makedirs(versions_dir, exist_ok=True)
    try:
        result = subprocess.run(["gatk", "--version"], capture_output=True, text=True, timeout=10)
        banner = (result.stdout or result.stderr or "").strip()
    except Exception:
        banner = ""
    gatk_version = banner.splitlines()[0] if banner else "unknown"

    def _version_from_banner(line: str) -> str:
        """The version out of GATK's banner line, or the line itself.

        `gatk --version` prints "The Genome Analysis Toolkit (GATK) v4.7.0.0". What
        belongs in a version field is 4.7.0.0. Removing the substring "GATK" from that
        sentence -- which is what this did -- leaves "The Genome Analysis Toolkit ()
        v4.7.0.0", empty parentheses and all, and that string is what the report's
        Platform and Citations table printed as GATK's version, and what its bwa row
        printed after the words "in GATK".

        Falls back to the whole line rather than to "unknown": a banner this does not
        recognize is still better evidence of what ran than nothing.
        """
        found = re.search(r"\bv?(\d+(?:\.\d+)+)", line or "")
        if found:
            return found.group(1)
        # Never an empty field: a whitespace-only banner strips to "", which would
        # write `"version": ""` into the manifest and print as nothing at all.
        return (line or "").strip() or "unknown"

    def _banner_version(label: str) -> str:
        found = re.search(rf"^{label} Version: (\S+)", banner, re.M)
        return found.group(1) if found else "unknown"

    with open(os.path.join(versions_dir, "gatk.json"), "w") as vf:
        ver_token = _version_from_banner(gatk_version)
        vf.write(
            json.dumps(
                {
                    "name": "GATK",
                    "version": ver_token,
                    "components": {
                        "picard": _banner_version("Picard"),
                        "htsjdk": _banner_version("HTSJDK"),
                        "samtools": _version_from(["samtools", "--version"], r"^samtools (\S+)"),
                        "bcftools": _version_from(["bcftools", "--version"], r"^bcftools (\S+)"),
                        "htslib": _version_from(["bcftools", "--version"], r"^Using htslib (\S+)"),
                        # bwa prints its version on stderr, with no flag for it.
                        "bwa": _version_from(["bwa"], r"^Version: (\S+)"),
                        # Which aligner a FASTQ, and the re-aligned ALT loci, go
                        # through on this install (ALIGN_ENGINE; the report credits
                        # the one that ran).
                        "align_engine": (
                            "spark"
                            if os.environ.get("ALIGN_ENGINE", "").strip().lower() == "spark"
                            else "bwa"
                        ),
                    },
                }
            )
        )
except Exception:
    pass

# Which assembly each reference name denotes. hg38 and grch38 are the same build
# (and here the same FASTA); hg19 and grch37 are the same build under different
# contig naming. Comparing builds rather than names keeps the CRAM reference check
# below from rejecting a caller who said "grch38" over a header that reads hg38.
REFERENCE_BUILDS = {
    'hg19': 'GRCh37',
    'grch37': 'GRCh37',
    'hg38': 'GRCh38',
    'grch38': 'GRCh38',
}

# Map reference genome names to file paths
REFERENCE_PATHS = {
    'hg19': os.path.join(REFERENCE_DIR, 'hg19', 'ucsc.hg19.fasta'),
    'hg38': os.path.join(REFERENCE_DIR, 'hg38', 'Homo_sapiens_assembly38.fasta'),
    'grch37': os.path.join(REFERENCE_DIR, 'grch37', 'human_g1k_v37.fasta'),
    'grch38': os.path.join(REFERENCE_DIR, 'hg38', 'Homo_sapiens_assembly38.fasta')  # symlink
}

# Liftover chain files, keyed by (source build, target build) -- REFERENCE_PATHS-style,
# under the same /reference bind mount, so genome-downloader (or an operator fetching
# by hand) can stage them once and every recreation of this container sees them.
#
# There is exactly one entry on purpose. The only liftover ZaroPGx performs is
# GRCh37 -> GRCh38, with UCSC's hg19ToHg38.over.chain.gz, which genome-downloader
# fetches over http and checks against a pinned SHA-256 (UCSC's https chains to a
# root Mozilla removed). /liftover-vcf checks it against the same pin
# (LIFTOVER_CHAIN_SHA256) before use, since the shared /reference can change after.
# htsjdk reads the chain through a decompressing reader, so it stays gzipped on disk.
#
# The chain's *source* contig names are UCSC-style (`chr1`) -- see the contig-prefix
# normalisation in run_liftover_pipeline(), which exists solely because of that fact.
LIFTOVER_CHAIN_PATHS = {
    ('GRCh37', 'GRCh38'): os.path.join(REFERENCE_DIR, 'chain', 'hg19ToHg38.over.chain.gz'),
    # The reverse direction, used only to express PharmCAT's GRCh38-only position list in
    # GRCh37 coordinates so a GRCh37 gVCF can be genotyped at positions it contains.
    # Never used on sample data: see derive_grch37_positions.
    ('GRCh38', 'GRCh37'): os.path.join(REFERENCE_DIR, 'chain', 'hg38ToHg19.over.chain.gz'),
}
LIFTOVER_CHAIN_SHA256 = CHAIN_SHA256

# PharmCAT's own position list, used by /gvcf-to-vcf as the interval list its
# reference-confidence pass is emitted over. Under the same /reference bind mount as
# the FASTAs and the chain above, for the same reason: staged once, visible to every
# recreation of this container.
#
# THIS FILE MUST BE RE-STAGED ON EVERY PHARMCAT BUMP. It is the matcher's own
# definition of which positions matter, and it changes between releases; a stale copy
# means the hom-ref calls are emitted at last release's positions while PharmCAT
# genotypes this release's, and the difference shows up as no-calls nobody ordered
# rather than as an error. Same trap the `pharmcat-references` volume carries in
# compose.yml. genome-downloader fetches it (docker/genome-downloader/downloader_api.py,
# pinned to PHARMCAT_VERSION), but only on a reference tree that has not already been
# marked complete -- see that module's `.download_complete` short-circuit. The
# authoritative copy for a running stack is the one inside the pgx_pharmcat image at
# /pharmcat/pharmcat_positions.vcf.
#
# Deliberately the plain `.vcf`, not `pharmcat_positions.vcf.bgz`: GATK reads an
# uncompressed VCF as an interval list without needing a tabix index alongside it, and
# the file is 1,226 records.
PHARMCAT_POSITIONS_PATH = os.path.join(
    REFERENCE_DIR, 'pharmcat', 'pharmcat_positions.vcf'
)
# Its pinned SHA-256 for the PharmCAT release the stack runs (compose passes the same
# PHARMCAT_VERSION as to genome-downloader). A release with no pin is not checked,
# as genome-downloader fetches it unpinned.
PHARMCAT_POSITIONS_PIN = PHARMCAT_POSITIONS_SHA256.get(
    os.environ.get("PHARMCAT_VERSION", "3.4.0")
)

# Builds /liftover-vcf accepts as `source_build`. An allowlist, not a passthrough:
# source_build is a caller-supplied form field, and everything it selects -- the chain,
# the log lines, the output naming -- must come from constants in this module, never
# from the request. Values are compared lowercased; both spellings of the one
# supported source build are accepted because the app-side detector says "GRCh37"
# while UCSC tooling and this module's own REFERENCE_PATHS say "hg19".
LIFTOVER_SOURCE_BUILDS = {
    'grch37': 'GRCh37',
    'hg19': 'GRCh37',
}

# Reject-rate ceiling for /liftover-vcf, as a fraction of all input records. A real
# GRCh37 -> GRCh38 liftover of NGS data rejects well under 1% of records (the builds
# differ in coordinates, not in most content), so a majority-rejected run does not
# mean "difficult file" -- it means the chain did not match the input at all, which
# in practice is a contig-naming mismatch or a wrong source build. Returning the
# few survivors as a "successful" VCF would silently drop most of the patient's
# variants and produce a clinically wrong report, so past this ceiling the run is
# an error, loudly. Env-overridable for deliberate experiments, never lowered by
# request fields.
LIFTOVER_MAX_REJECT_FRACTION = float(os.environ.get('LIFTOVER_MAX_REJECT_FRACTION', '0.5'))

# In-memory GATK run tracker only — not the ORM Job /api/v1/jobs entity (137c).
jobs = {}  # job_id -> job_info

# Store running processes by workflow_id for cancellation
running_processes: Dict[str, Dict[str, Any]] = {}

class CancelRequest(BaseModel):
    job_id: str
    patient_id: str
    action: str

def register_process(workflow_id: str, pid: int, process_info: Dict[str, Any] = None):
    """Register a running process for a workflow."""
    running_processes[workflow_id] = {
        "pid": pid,
        "start_time": time.time(),
        **(process_info or {})
    }
    logger.info(f"Registered process {pid} for workflow {workflow_id}")

def unregister_process(job_id: str):
    """Unregister a process when it completes normally."""
    if job_id in running_processes:
        del running_processes[job_id]
        logger.info(f"Unregistered process for job {job_id}")

# Job status tracking
JOB_STATUS_PENDING = "pending"
JOB_STATUS_INDEXING = "indexing"
JOB_STATUS_RUNNING = "running"
JOB_STATUS_COMPLETED = "completed"
JOB_STATUS_ERROR = "error"

# Extensions this service recognises, longest first so `.vcf.gz` wins over `.gz`.
# The stored filename's extension is always one of these literals, never a slice of
# the upload's own name.
#
# The compound `.gz` forms come first: an extension is chosen by the first
# `endswith` that matches, so a bare `.gz` variant added later must never precede
# the two-part form it is a suffix of.
#
# Kept byte-for-byte in step with app/main.py's copy -- tests/test_upload_name_sanitiser.py
# asserts the two tuples are equal, so neither may be edited alone.
SAFE_UPLOAD_EXTENSIONS = (
    ".vcf.gz",
    ".fastq.gz",
    ".fq.gz",
    ".vcf",
    ".bcf",
    ".bam",
    ".cram",
    ".sam",
    ".fastq",
    ".fq",
)


def safe_upload_name(filename, local_job_id):
    """Return a shell- and filesystem-safe name to store an upload under.

    `file.filename` is attacker-controlled: it arrives in the multipart body and
    nothing upstream of this service sanitises it. `os.path.basename` is not enough
    -- `;`, `|`, `$(...)` and backticks are all legal in a POSIX filename, so a name
    like `x;touch /tmp/pwned;.bam` is stored happily and then means something to any
    shell the path reaches.

    werkzeug's secure_filename would be the obvious reuse, but werkzeug is not
    installed in this image -- see Dockerfile.gatk-api, which installs only fastapi,
    uvicorn, httpx, requests, psutil and python-multipart. Rather than add a
    dependency or hand-roll a filter that has to be right about every metacharacter,
    the name is rebuilt from parts this module controls:

      <allowlisted fragment of the original>_<our uuid><extension from the tuple above>

    Every byte of the result is therefore either [A-Za-z0-9_-], our own uuid, or one
    of the literal extensions above. The fragment is kept only so logs and on-disk
    debugging still resemble the upload; correctness does not depend on it.

    app/main.py carries a deliberate, behaviourally identical copy of this function
    (it dropped its bare secure_filename, which returned "" for a name like "...").
    The two are kept in step by tests/test_upload_name_sanitiser.py, which execs
    this one out of the source and asserts both return the same name for every
    entry in an adversarial corpus. Change one and you must change the other.
    """
    original = os.path.basename(filename or "")
    lowered = original.lower()

    extension = ""
    for candidate in SAFE_UPLOAD_EXTENSIONS:
        if lowered.endswith(candidate):
            extension = candidate
            break

    stem_source = original[: len(original) - len(extension)] if extension else original
    # Allowlist, not denylist: anything not explicitly safe is dropped.
    fragment = re.sub(r"[^A-Za-z0-9_-]", "", stem_source)[:40]

    return f"{fragment or 'upload'}_{local_job_id}{extension}"


def stored_extension(name):
    """Return the SAFE_UPLOAD_EXTENSIONS suffix of a stored upload name, or "".

    Deliberately not `os.path.splitext(name)[1]`, which every caller here used
    to use. splitext returns only the *final* component, so a `.vcf.gz` upload
    came back as `.gz` -- and every membership test downstream was written
    against the literal `'.vcf.gz'`, which `.gz` can never equal. A bgzipped VCF
    therefore fell past `['.vcf', '.vcf.gz']`, past `['.bam', '.cram', '.sam']`,
    and into the `else`, where /variant-call answered
    `400 Unsupported file format: .gz`; reference auto-detection was skipped for
    the same reason, one branch earlier. The tests are in
    tests/test_gatk_api_no_mock_bam.py.

    `name` is always the output of safe_upload_name(), so by construction its
    extension is one of the SAFE_UPLOAD_EXTENSIONS literals or nothing at all.
    Matching longest-first against that same tuple -- the one the sanitiser
    chose from -- is exact rather than a heuristic, and keeps the two halves
    from drifting: an extension the sanitiser learns to preserve is one this
    function learns to recognise, in the same edit.
    """
    lowered = (name or "").lower()
    for candidate in SAFE_UPLOAD_EXTENSIONS:
        if lowered.endswith(candidate):
            return candidate
    return ""


def stored_stem(name):
    """`name` with its SAFE_UPLOAD_EXTENSIONS suffix removed.

    The other half of the same defect: `os.path.splitext(name)[0]` leaves the
    `.vcf` on a `.vcf.gz` name, so the derived output was `<name>.vcf.vcf`.
    """
    extension = stored_extension(name)
    return name[: len(name) - len(extension)] if extension else name


def parse_heap_gb(value, default=20):
    """MAX_MEMORY as whole GiB: `20g`, `20G`, `20` (GiB) or `20480m`/`20480M`.

    Anything else logs and returns `default` rather than raising: this runs once per
    job, and an operator's typo should not fail variant calling outright.
    """
    text = str(value).strip().lower()
    try:
        if text.endswith("g"):
            gb = int(text[:-1])
        elif text.endswith("m"):
            gb = int(text[:-1]) // 1024
        else:
            gb = int(text)
    except ValueError:
        logger.warning(f"MAX_MEMORY={value!r} is not a heap size; using {default}g")
        return default
    return max(gb, 1)


def haplotypecaller_java_options(file_size_gb, total_memory_gb=None, max_memory=None):
    """The HaplotypeCaller JVM flags, sized by MAX_MEMORY.

    Inputs under 2 GB (and a host whose memory could not be read) get MAX_MEMORY.
    Larger inputs get 70% of the container's memory, capped at MAX_MEMORY. The
    first two used to pin -Xms20G/-Xmx20G whatever MAX_MEMORY said, while the log
    line claimed MAX_MEMORY.
    """
    heap_gb = parse_heap_gb(MAX_MEMORY if max_memory is None else max_memory)
    if file_size_gb > 2.0 and total_memory_gb is not None:
        heap_gb = max(min(int(total_memory_gb * 0.7), heap_gb), 1)
        return f"-Xms{heap_gb}G -Xmx{heap_gb}G -XX:ParallelGCThreads=2 -XX:+UseG1GC"
    return f"-Xms{heap_gb}G -Xmx{heap_gb}G -XX:ParallelGCThreads=2"


def build_haplotypecaller_argv(
    java_options, reference_path, input_path, output_path, regions=None, excluded_contigs=None
):
    """Build the GATK HaplotypeCaller command as an argv list.

    A list, never a string: `input_path` derives from an uploaded filename and
    `regions` is a caller-supplied form field, and both used to be interpolated into
    a `shell=True` command string. As argv, every element is one token no matter what
    it contains, so there is nothing for a shell to reinterpret.
    """
    argv = [
        "gatk",
        "--java-options",
        java_options,
        "HaplotypeCaller",
        "-R",
        reference_path,
        "-I",
        input_path,
        "-O",
        output_path,
    ]
    if regions:
        argv += ["-L", str(regions)]
    for contig in excluded_contigs or []:
        argv += ["-XL", str(contig)]
    argv += ["--verbosity", "INFO"]
    return argv


def index_bam_file(job_id, bam_path):
    """
    Create an index for a BAM file using samtools.

    Args:
        job_id: ID of the job for tracking
        bam_path: Path to the BAM file to index

    Returns:
        tuple: (success, message)
    """
    try:
        logger.info(f"Job {job_id}: Indexing BAM file: {bam_path}")
        update_job_status(job_id, JOB_STATUS_INDEXING, progress=10, message="Starting BAM indexing")

        # Check if samtools is installed
        try:
            # Check samtools without text decoding to avoid encoding issues
            subprocess.run(["samtools", "--version"], capture_output=True, check=True)
            logger.debug(f"Job {job_id}: samtools is installed")
            update_job_status(job_id, JOB_STATUS_INDEXING, progress=15, message="samtools found")
            
            # List argv, not shell=True: bam_path is built from an uploaded filename.
            cmd = ["samtools", "index", bam_path]
            logger.info(f"Job {job_id}: Running command: {' '.join(cmd)}")
            update_job_status(job_id, JOB_STATUS_INDEXING, progress=20, message="Running samtools index")

            process = subprocess.run(cmd, check=True, capture_output=True)
        except (subprocess.SubprocessError, FileNotFoundError):
            error_msg = "samtools not found - check container configuration"
            logger.error(f"Job {job_id}: {error_msg}")
            update_job_status(job_id, JOB_STATUS_ERROR, progress=100, message=error_msg)
            return False, error_msg

        # Check if index file was created
        index_path = f"{bam_path}.bai"
        if os.path.exists(index_path):
            logger.info(f"Job {job_id}: Successfully indexed BAM file, index at {index_path}")
            update_job_status(job_id, JOB_STATUS_INDEXING, progress=30, 
                             message="BAM file indexed successfully", output_file=index_path)
            return True, f"Created index at {index_path}"
        else:
            logger.warning(f"Job {job_id}: Index command completed but no index file found at {index_path}")
            update_job_status(job_id, JOB_STATUS_ERROR, progress=100, 
                             message=f"Index command completed but no index file found at {index_path}")
            return False, "Index command completed but no index file found"

    except subprocess.CalledProcessError as e:
        error_msg = f"Error indexing BAM file: {str(e)}"
        logger.error(f"Job {job_id}: {error_msg}")
        update_job_status(job_id, JOB_STATUS_ERROR, progress=100, message=error_msg)
        return False, error_msg
    except Exception as e:
        error_msg = f"Unexpected error while indexing BAM file: {str(e)}"
        logger.error(f"Job {job_id}: {error_msg}")
        update_job_status(job_id, JOB_STATUS_ERROR, progress=100, message=error_msg)
        return False, error_msg

def update_job_status(job_id, status, progress=None, message=None, output_file=None, error=None, extras=None):
    """Update job status with more detailed information and logging"""
    if job_id not in jobs:
        logger.warning(f"Attempting to update non-existent job: {job_id}")
        return
    
    job = jobs[job_id]
    
    # Update values if provided
    if status is not None:
        job["status"] = status
    if progress is not None:
        job["progress"] = progress
    if message is not None:
        job["message"] = message
    if output_file is not None:
        job["output_file"] = output_file
    if error is not None:
        job["error"] = error
    if extras is not None:
        if "extras" not in job:
            job["extras"] = {}
        # Update extras with new information
        job["extras"].update(extras)
    
    # Update timestamp
    job["updated_at"] = time.time()
    
    # Log the update
    logger.info(f"Job {job_id}: Status updated to {status}, Progress: {progress}%, Message: {message}")

async def run_variant_calling(local_job_id, input_path, output_path, reference_path, regions=None, zaro_job_id=None, patient_id=None):
    """Run GATK HaplotypeCaller with dynamic memory allocation based on input file size."""
    try:
        # HaplotypeCaller refuses a reference without its .dict. Synchronous on purpose:
        # this coroutine always runs under asyncio.run on its own worker thread (see
        # /variant-call), so blocking here never stalls the server's event loop.
        ensure_sequence_dictionary(reference_path)

        # Initialize job client if Zaro Job PK is provided
        job_client = None
        if zaro_job_id:
            try:
                job_client = JobClient(job_id=zaro_job_id, step_name="gatk_variant_calling")
            except Exception as e:
                logger.warning(f"Failed to initialize workflow client: {e}")
                job_client = None
        # Check file size and customize memory settings
        file_size = os.path.getsize(input_path)
        file_size_gb = file_size / (1024 * 1024 * 1024)
        
        # Get available memory from container
        try:
            total_memory_bytes = psutil.virtual_memory().total
            total_memory_gb = total_memory_bytes / (1024 * 1024 * 1024)
            
            # Log memory information
            logger.info(f"Job {local_job_id}: System memory - Total: {total_memory_gb:.2f}GB, File size: {file_size_gb:.2f}GB")
            
            java_options = haplotypecaller_java_options(file_size_gb, total_memory_gb)
            logger.info(f"Job {local_job_id}: HaplotypeCaller JVM options: {java_options}")
        except Exception as mem_error:
            # Fall back to MAX_MEMORY if we can't get memory info
            logger.warning(f"Job {local_job_id}: Failed to get system memory info: {str(mem_error)}. Using MAX_MEMORY={MAX_MEMORY}")
            java_options = haplotypecaller_java_options(file_size_gb)
                
        # Update job status
        update_job_status(local_job_id, JOB_STATUS_RUNNING, progress=30, 
                         message="Running GATK HaplotypeCaller for variant calling")
        
        # Define regions argument if provided
        regions_arg = ""
        if regions:
            regions_arg = f"-L {regions}"
        
        # Create directory for output if it doesn't exist
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        
        # Track excluded contigs in case we need to retry
        excluded_contigs = []
        max_retries = 2  # Allow up to 2 retries for contig issues
        
        # Store information about non-human contigs found
        non_human_contigs = {
            "detected": [],
            "excluded": [],
            "identified_types": []
        }
        
        # Viral and non-human contig information for reporting
        contig_info = {
            "chrEBV": {
                "name": "Epstein-Barr virus (EBV)", 
                "type": "viral",
                "description": "Human herpesvirus 4, commonly present in saliva and associated with mononucleosis"
            },
            "chrHPV": {
                "name": "Human Papillomavirus (HPV)", 
                "type": "viral",
                "description": "DNA virus associated with various types of cancer"
            },
            "NC_007605": {
                "name": "Epstein-Barr virus (EBV)", 
                "type": "viral",
                "description": "Alternative contig name for EBV"
            },
            "chrVirus": {
                "name": "Unspecified viral sequences", 
                "type": "viral",
                "description": "Generic viral contig"
            },
            "chrMito": {
                "name": "Mitochondrial DNA", 
                "type": "mitochondrial",
                "description": "Mitochondrial genome sequence, often with different ploidy"
            }
        }
        
        for attempt in range(max_retries + 1):
            try:
                if excluded_contigs:
                    logger.info(f"Job {local_job_id}: Excluding contigs: {', '.join(excluded_contigs)}")

                # Set up the command as argv -- input_path comes from an uploaded
                # filename and regions is a caller-supplied form field.
                cmd = build_haplotypecaller_argv(
                    java_options,
                    reference_path,
                    input_path,
                    output_path,
                    regions=regions,
                    excluded_contigs=excluded_contigs,
                )

                # Log the command being run
                logger.info(f"Job {local_job_id}: Running GATK command (attempt {attempt+1}/{max_retries+1}): {' '.join(cmd)}")

                # Prepare the subprocess
                process = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                    universal_newlines=True
                )
                
                # Register process for cancellation if we have workflow context
                if zaro_job_id:
                    # Track specific file paths for cleanup
                    cleanup_paths = [input_path, output_path]
                    register_process(zaro_job_id, process.pid, {
                        "job_id": local_job_id,
                        "patient_id": patient_id,
                        "cleanup_paths": cleanup_paths
                    })
                
                # Track the current chromosome and progress
                current_chromosome = "Unknown"
                chromosomes_processed = []
                chromosomes_expected = []
                
                # Check for contig errors during execution
                contig_error = None
                
                # Get a list of expected chromosomes from the reference
                try:
                    # Use samtools to list expected chromosomes from the reference
                    fai_path = f"{reference_path}.fai"
                    if os.path.exists(fai_path):
                        with open(fai_path, 'r') as f:
                            chromosomes_expected = [line.split()[0] for line in f]
                            logger.info(f"Job {local_job_id}: Found {len(chromosomes_expected)} chromosomes in reference: {', '.join(chromosomes_expected[:5])}...")
                    else:
                        logger.warning(f"Job {local_job_id}: Reference index file not found at {fai_path}")
                except Exception as e:
                    logger.warning(f"Job {local_job_id}: Could not determine chromosome list: {str(e)}")
                
                # Function to update progress based on chromosome position
                def update_progress_by_chromosome(chrom):
                    # If we don't have an expected list, guess based on standard human genome
                    if not chromosomes_expected:
                        # Approximate chromosomes for human genome
                        standard_chroms = [f"chr{i}" for i in range(1, 23)] + ["chrX", "chrY", "chrM"]
                        alt_chroms = [str(i) for i in range(1, 23)] + ["X", "Y", "MT"]
                        
                        if chrom in standard_chroms:
                            idx = standard_chroms.index(chrom)
                            progress = 30 + min(60 * idx / len(standard_chroms), 60)
                        elif chrom in alt_chroms:
                            idx = alt_chroms.index(chrom)
                            progress = 30 + min(60 * idx / len(alt_chroms), 60)
                        else:
                            # Unknown chromosome format, use count-based
                            progress = 30 + min(60 * len(chromosomes_processed) / 24, 60)
                    else:
                        # We have the expected chromosome list
                        if chrom in chromosomes_expected:
                            idx = chromosomes_expected.index(chrom)
                            progress = 30 + min(60 * idx / len(chromosomes_expected), 60)
                        else:
                            # Unknown chromosome
                            progress = 30 + min(60 * len(chromosomes_processed) / len(chromosomes_expected), 60)
                    
                    return int(progress)
                
                # Function to get GATK process memory usage
                def get_gatk_memory_usage():
                    try:
                        # Find all Java processes
                        java_processes = []
                        for proc in psutil.process_iter(['pid', 'name', 'cmdline']):
                            try:
                                if proc.name() == 'java' and any('gatk' in cmd.lower() if cmd else False for cmd in proc.cmdline()):
                                    java_processes.append(proc)
                            except (psutil.NoSuchProcess, psutil.AccessDenied):
                                pass
                        
                        # Get memory usage of all Java processes that might be GATK
                        if java_processes:
                            total_memory = 0
                            for proc in java_processes:
                                try:
                                    mem_info = proc.memory_info()
                                    total_memory += mem_info.rss
                                except:
                                    pass
                            return total_memory / (1024 * 1024)  # Return in MB
                        
                        # If we can't find GATK process, try to get system-wide Java memory
                        java_mem = 0
                        for proc in psutil.process_iter(['pid', 'name']):
                            try:
                                if proc.name() == 'java':
                                    java_mem += proc.memory_info().rss
                            except:
                                pass
                        return java_mem / (1024 * 1024)  # Return in MB
                    except Exception as e:
                        logger.debug(f"Job {local_job_id}: Could not get GATK memory usage: {str(e)}")
                        return None
                
                # Process output line by line
                for line in iter(process.stdout.readline, ''):
                    # Log the GATK output
                    logger.debug(f"Job {local_job_id}: GATK output: {line.strip()}")
                    
                    # Check for contig not present errors
                    contig_not_present_match = re.search(r'Contig\s+(\S+)\s+not\s+present', line)
                    if contig_not_present_match:
                        missing_contig = contig_not_present_match.group(1)
                        contig_error = f"Contig {missing_contig} not present in reference"
                        logger.warning(f"Job {local_job_id}: {contig_error}")
                        
                        # Add to excluded contigs for next attempt
                        if missing_contig not in excluded_contigs:
                            excluded_contigs.append(missing_contig)
                            
                            # Add to non-human contigs detected list if not already there
                            if missing_contig in contig_info:
                                contig_type = contig_info[missing_contig]["type"]
                                if contig_type not in non_human_contigs["identified_types"]:
                                    non_human_contigs["identified_types"].append(contig_type)
                    
                    # Extract chromosome information
                    if 'Starting traversal' in line or 'Start traversal' in line or 'Processing' in line:
                        # Capture the current chromosome being processed
                        chrom_match = re.search(r'(chr\w+|scaffold\w+|\d+|X|Y|MT)', line)
                        if chrom_match:
                            new_chromosome = chrom_match.group(0)
                            if new_chromosome != current_chromosome:
                                logger.info(f"Job {local_job_id}: GATK processing chromosome: {new_chromosome}")
                                current_chromosome = new_chromosome
                                if new_chromosome not in chromosomes_processed:
                                    chromosomes_processed.append(new_chromosome)
                            
                            # Update progress based on chromosome position
                            progress = update_progress_by_chromosome(current_chromosome)
                            
                            # Get memory usage
                            memory_usage = get_gatk_memory_usage()
                            memory_info = f"({int(memory_usage)}MB used)" if memory_usage else ""
                            
                            # Update job status
                            update_job_status(local_job_id, JOB_STATUS_RUNNING, progress=progress,
                                            message=f"Processing chromosome {current_chromosome} {memory_info}")
                            
                            # Update workflow step with progress for proper mapping
                            if zaro_job_id and job_client:
                                try:
                                    await job_client.update_step_status(
                                        "running",
                                        f"Processing chromosome {current_chromosome} {memory_info}",
                                        output_data={"progress_percent": progress}
                                    )
                                except Exception as e:
                                    logger.warning(f"Failed to update workflow step progress: {e}")
                    
                    # Look for progress information
                    elif 'Progress:' in line:
                        # Try to extract percentage if GATK outputs it
                        progress_match = re.search(r'(\d+\.\d+)%', line)
                        if progress_match:
                            gatk_progress = float(progress_match.group(1))
                            # Scale to our 30-90% range
                            progress = 30 + min(gatk_progress * 0.6, 60)
                            
                            # Get memory usage
                            memory_usage = get_gatk_memory_usage()
                            memory_info = f"({int(memory_usage)}MB used)" if memory_usage else ""
                            
                            update_job_status(local_job_id, JOB_STATUS_RUNNING, progress=int(progress),
                                            message=f"GATK Progress: {gatk_progress:.1f}% {memory_info}")
                            
                            # Update workflow step with progress for proper mapping
                            if zaro_job_id and job_client:
                                try:
                                    await job_client.update_step_status(
                                        "running",
                                        f"GATK Progress: {gatk_progress:.1f}% {memory_info}",
                                        output_data={"progress_percent": int(progress)}
                                    )
                                except Exception as e:
                                    logger.warning(f"Failed to update workflow step progress: {e}")
                    
                    # Check for errors
                    elif 'ERROR' in line:
                        logger.error(f"Job {local_job_id}: GATK error: {line.strip()}")
                    
                    # Periodically update memory usage even without progress update
                    elif line.strip() and random.random() < 0.1:  # 10% chance to update on any output line
                        # Get memory usage
                        memory_usage = get_gatk_memory_usage()
                        if memory_usage:
                            # Get progress based on chromosomes
                            if chromosomes_processed:
                                progress = update_progress_by_chromosome(chromosomes_processed[-1])
                            else:
                                progress = 30  # Default starting progress
                            
                            update_job_status(local_job_id, JOB_STATUS_RUNNING, progress=progress,
                                            message=f"Running GATK HaplotypeCaller ({int(memory_usage)}MB used)")
                
                # Wait for process to complete and get return code
                return_code = process.wait()
                
                # Unregister process when done
                if zaro_job_id:
                    unregister_process(zaro_job_id)
                
                # If we had a contig error but the process exited with a non-zero code, retry
                if return_code != 0 and contig_error and attempt < max_retries:
                    logger.warning(f"Job {local_job_id}: GATK failed with contig error. Will retry excluding: {', '.join(excluded_contigs)}")
                    continue  # Try again with excluded contigs
                
                # If we reach here, either the process succeeded, or it failed without a contig error
                if return_code != 0:
                    raise subprocess.CalledProcessError(return_code, cmd)
                
                # Command completed successfully
                logger.info(f"Job {local_job_id}: GATK command completed successfully")
                
                # Update non-human contigs excluded list
                non_human_contigs["excluded"] = excluded_contigs.copy()
                
                # Prepare extras data for reporting
                extras_data = {
                    "non_human_contigs": non_human_contigs
                }
                
                # Add detailed contig information if available
                if non_human_contigs["detected"]:
                    extras_data["contig_details"] = {}
                    for contig in non_human_contigs["detected"]:
                        if contig in contig_info:
                            extras_data["contig_details"][contig] = contig_info[contig]
                        else:
                            extras_data["contig_details"][contig] = {
                                "name": f"Unknown contig ({contig})",
                                "type": "unknown",
                                "description": "Contig not found in reference genome"
                            }
                
                # Verify the output file exists
                if not os.path.exists(output_path):
                    raise Exception(f"GATK completed but output file not found: {output_path}")
                
                # Update job status
                update_job_status(local_job_id, JOB_STATUS_COMPLETED, progress=100, 
                                message=f"Variant calling complete{' (excluded: ' + ', '.join(excluded_contigs) + ')' if excluded_contigs else ''}",
                                output_file=output_path,
                                extras=extras_data)
                
                return output_path
                
            except subprocess.CalledProcessError as e:
                # If this was our last attempt, raise the error
                if attempt == max_retries:
                    error_message = f"GATK command failed with exit code {e.returncode}"
                    logger.error(f"Job {local_job_id}: {error_message}")
                    
                    update_job_status(local_job_id, JOB_STATUS_ERROR, progress=100, 
                                    message="GATK variant calling failed",
                                    error=error_message)
                    return None
                else:
                    # If no contig error was detected but we still failed, check if we should retry
                    if not excluded_contigs:
                        # No specific contig issues detected, but let's try a general fix
                        # Add common non-human contigs that might cause issues
                        common_viral_contigs = ["chrEBV", "chrHPV", "NC_007605", "chrVirus"]
                        for viral_contig in common_viral_contigs:
                            if viral_contig not in excluded_contigs:
                                excluded_contigs.append(viral_contig)
                                # Add to detected list for reporting
                                if viral_contig not in non_human_contigs["detected"]:
                                    non_human_contigs["detected"].append(viral_contig)
                                    # Add contig type if available
                                    if viral_contig in contig_info:
                                        contig_type = contig_info[viral_contig]["type"]
                                        if contig_type not in non_human_contigs["identified_types"]:
                                            non_human_contigs["identified_types"].append(contig_type)
                                            
                                logger.info(f"Job {local_job_id}: Proactively excluding viral contig {viral_contig} for retry")
                    
                    logger.warning(f"Job {local_job_id}: GATK attempt {attempt+1} failed, will retry excluding {len(excluded_contigs)} contigs")
                    continue
        
    except Exception as e:
        error_message = f"Error running GATK HaplotypeCaller: {str(e)}"
        logger.exception(f"Job {local_job_id}: {error_message}")
        
        update_job_status(local_job_id, JOB_STATUS_ERROR, progress=100, 
                         message="GATK variant calling failed",
                         error=error_message)
        return None

@app.get("/health")
def health_check():
    """Health check endpoint with enhanced information"""
    # Count jobs by status for monitoring
    status_counts = {}
    for job in jobs.values():
        status = job.get("status", "unknown")
        status_counts[status] = status_counts.get(status, 0) + 1
    
    return {
        "status": "healthy",
        "timestamp": time.time(),
        "jobs_count": len(jobs),
        "jobs_by_status": status_counts,
        "reference_genomes": list(REFERENCE_PATHS.keys()),
    }

@app.get("/jobs")
def list_jobs(status: Optional[str] = None):
    """List all jobs (with optional filtering)"""
    result = []
    for job_id, job_info in jobs.items():
        # Apply status filter if specified
        if status and job_info.get('status') != status:
            continue
            
        # Include basic info for each job
        result.append({
            "job_id": job_id,
            "status": job_info.get("status"),
            "progress": job_info.get("progress"),
            "message": job_info.get("message"),
            "created_at": job_info.get("created_at"),
            "updated_at": job_info.get("updated_at"),
        })
    
    return result

# Assembly-defining sequence lengths, keyed by the @SQ SN name with any `chr`
# prefix removed (GRCh37/b37 headers say `1`, hg19/hg38 headers say `chr1`) and
# valued with the *assembly*, not with a reference key -- which reference file
# an assembly corresponds to also depends on the naming convention, below.
#
# These are exact facts about the assemblies, not heuristics: no two GRC builds
# give the same chromosome the same length, and a nine-digit number appearing as
# the LN of the correspondingly named @SQ record cannot be a coincidence the way
# a three-byte substring can.
#
# Every value below was read out of the sequence dictionaries this deployment
# actually ships, not recalled: reference/hg38/Homo_sapiens_assembly38.dict,
# reference/hg19/ucsc.hg19.dict and reference/grch37/human_g1k_v37.dict. They
# cannot be pinned by a test -- reference/ is gitignored (.gitignore:203), the
# same reason tests/test_pharmcat_schema_gate_265.py's data/reports glob is empty
# in a fresh checkout -- so re-read them if you touch this table.
#
# The T2T-CHM13v2 rows are the exception, and the exception is the point: this
# deployment stages no CHM13 reference, so those values came from UCSC's
# hs1.chrom.sizes cross-checked against NCBI GCF_009914755.1 (added 2026-08-31,
# mirroring app/api/utils/header_inspector.py's CONTIG_LENGTH_ASSEMBLIES -- a
# separate image cannot import from the app, so the duplication is deliberate).
# They cover the same four chromosomes the rows above do, because that is what
# this table is for; the app's copy carries eleven, and the app is what refuses
# the upload. None of the four collides with a GRCh37 or GRCh38 length here.
# chrM is excluded on purpose: 16569 in CHM13 and GRCh38 alike, so it names
# nothing.
SQ_LENGTH_ASSEMBLIES = {
    ('1', 248956422): 'GRCh38',
    ('1', 249250621): 'GRCh37',
    ('1', 248387328): 'T2T-CHM13v2',
    ('2', 242193529): 'GRCh38',
    ('2', 243199373): 'GRCh37',
    ('2', 242696752): 'T2T-CHM13v2',
    ('3', 198295559): 'GRCh38',
    ('3', 198022430): 'GRCh37',
    ('3', 201105948): 'T2T-CHM13v2',
    ('X', 156040895): 'GRCh38',
    ('X', 155270560): 'GRCh37',
    ('X', 154259566): 'T2T-CHM13v2',
}

# (assembly, sequences are chr-prefixed) -> the REFERENCE_PATHS key whose FASTA
# a file of that description can actually be aligned against.
#
# The naming convention is evidence, not cosmetics. The two GRCh37 dictionaries
# this deployment ships carry the same four lengths under different names --
# ucsc.hg19.dict says `SN:chr1`, human_g1k_v37.dict says `SN:1` -- and they are
# two different FASTAs, so a b37-named file run against ucsc.hg19.fasta fails on
# incompatible contigs (and vice versa). Throwing the prefix away and answering
# only "GRCh37" would leave the caller a 50/50 guess between them on the one axis
# that decides whether the run can work at all.
#
# They are not even the same sequence throughout: hg19 chr3 is
# M5:641e4338fa8d52a5b781bd2a2c08d3c3 and b37 3 is
# M5:fdfd811849cc2fadebc929bb925902e5, identical length notwithstanding.
#
# GRCh38 has one entry because it has one file: REFERENCE_PATHS['grch38'] is the
# same path string as REFERENCE_PATHS['hg38'], and reference/grch38/ holds a
# symlink to it. There is no un-prefixed GRCh38 FASTA here to point at.
#
# T2T-CHM13v2 has NO entry, deliberately: no CHM13 FASTA is staged, so there is
# nothing to point at and inventing a key would mean running a CHM13 file
# against GRCh38. reference_from_sam_header therefore reports a recognised
# CHM13 header as *undetectable* and says so in the log -- see the .get() there.
ASSEMBLY_REFERENCE_KEYS = {
    ('GRCh38', True): 'hg38',
    ('GRCh38', False): 'hg38',
    ('GRCh37', True): 'hg19',
    ('GRCh37', False): 'grch37',
}


def is_chr_prefixed(name):
    """True when an @SQ SN uses UCSC-style `chr1` rather than Ensembl/b37 `1`."""
    return (name or '').strip().lower().startswith('chr')


def normalise_sq_name(name):
    """`chr1` / `1` / `CHR1` -> `1`, so both naming conventions match one table."""
    name = (name or '').strip()
    if name.lower().startswith('chr'):
        name = name[3:]
    return name.upper()


def reference_from_sam_header(header):
    """Return the REFERENCE_PATHS key a SAM/BAM/CRAM header states, or None.

    Reads the @SQ records, which are the header's actual description of the
    coordinate system every alignment in the file is expressed in -- as opposed
    to a three-character token appearing somewhere in the first 10 KiB, which
    over BGZF is deflate output and carries no information at all.

    Answers with a *reference key* (`hg38` / `hg19` / `grch37`), not merely an
    assembly, because naming the assembly is not enough to pick a FASTA: GRCh37
    ships here twice, as chr-prefixed ucsc.hg19.fasta and un-prefixed
    human_g1k_v37.fasta, and aligning against the wrong one of those pair fails
    on incompatible contigs. The SN prefix says which, so it is read rather than
    discarded -- see ASSEMBLY_REFERENCE_KEYS.

    Parses field-wise rather than matching a literal `"SN:chr1\\tLN:248956422"`:
    SAM tags are unordered, so a header carrying `SN:chr1 M5:... LN:248956422`
    describes exactly the same assembly and used to read as undetectable.

    A header whose @SQ records point at two different assemblies -- or at one
    assembly under both naming conventions -- is reported as *undetectable*, not
    as whichever appeared first. Either combination means the file is not what
    any single answer would claim, and guessing is precisely the failure being
    removed here.

    Falls back to the `-R <path>` of an @PG line only when the @SQ records said
    nothing -- a recorded command line is evidence about the tool run, not about
    the records in this file, and can survive a subsequent liftover.
    """
    seen = set()
    program_lines = []

    for line in (header or '').splitlines():
        if line.startswith('@PG'):
            program_lines.append(line)
            continue
        if not line.startswith('@SQ'):
            continue

        raw_name = None
        length = None
        for field in line.split('\t')[1:]:
            if field.startswith('SN:'):
                raw_name = field[3:]
            elif field.startswith('LN:'):
                try:
                    length = int(field[3:].strip())
                except ValueError:
                    length = None
        if raw_name is None or length is None:
            continue
        assembly = SQ_LENGTH_ASSEMBLIES.get((normalise_sq_name(raw_name), length))
        if assembly:
            seen.add((assembly, is_chr_prefixed(raw_name)))

    if len(seen) == 1:
        # .get(), not [] : SQ_LENGTH_ASSEMBLIES names T2T-CHM13v2 so that a CHM13
        # header is recognised, and no CHM13 FASTA is staged for it to map onto.
        # A KeyError here would turn a recognised-but-unrunnable build into a 500;
        # "undetectable" is the same honest answer the >1 case gives.
        assembly, chr_prefixed = seen.pop()
        detected = ASSEMBLY_REFERENCE_KEYS.get((assembly, chr_prefixed))
        if detected is None:
            logger.warning(
                f"Header @SQ records describe {assembly}, which this deployment "
                f"stages no reference for; reporting it as undetectable rather "
                f"than aligning it against a different assembly"
            )
            return None
        logger.info(f"Detected {detected} from the @SQ records in the header")
        return detected
    if len(seen) > 1:
        logger.warning(
            f"Header @SQ records describe more than one reference "
            f"({sorted(seen)}); reporting it as undetectable rather than "
            f"picking one"
        )
        return None

    for line in program_lines:
        # `-R` is GATK's reference flag, but it is *bwa mem's read-group* flag,
        # where the token is an @RG string and any hg19/hg38 inside it is a
        # sample or library name. Requiring the capture to look like a FASTA
        # path keeps a read group from being read as a reference.
        ref_path_match = re.search(r'-R\s+(\S+)', line)
        if not ref_path_match:
            continue
        ref_path = ref_path_match.group(1)
        if not re.search(r'\.(fa|fasta|fna)(\.gz)?$', ref_path, re.IGNORECASE):
            logger.info(
                f"Ignoring @PG -R value {ref_path!r}: not a FASTA path, so it is "
                f"a read group rather than a reference"
            )
            continue
        logger.info(f"Found reference path in @PG line: {ref_path}")
        if "hg38" in ref_path or "GRCh38" in ref_path:
            return "hg38"
        if "hg19" in ref_path:
            return "hg19"
        if "GRCh37" in ref_path or "g1k_v37" in ref_path:
            return "grch37"

    return None


def looks_like_text(blob):
    """True when a byte string is plausibly a text header rather than a container.

    The token scan below is only meaningful over text. Over compressed bytes --
    BGZF, which is what BAM, CRAM, BCF and bgzipped VCF all are -- `b38` and
    `b37` are three-byte substrings that turn up by chance roughly once in a few
    hundred files, and a chance hit used to *override* the caller's own
    reference_genome. A NUL byte or an undecodable sequence is proof the buffer
    is not a header, so the scan is skipped rather than believed.

    `blob` is a fixed-size read off the front of a file, so its last few bytes
    may be half of a multi-byte character that the rest of the file completes.
    Up to three trailing bytes are therefore dropped before giving up -- a
    truncated character is an artefact of the read, not evidence of a container,
    and failing on it would silently skip the scan for any UTF-8 text file whose
    10240th byte happened to land mid-character.
    """
    if not blob or b'\x00' in blob:
        return False
    for trim in range(0, 4):
        candidate = blob[: len(blob) - trim] if trim else blob
        if not candidate:
            return False
        try:
            candidate.decode('utf-8')
            return True
        except UnicodeDecodeError:
            continue
    return False


def detect_reference(file_path, default_reference='hg38'):
    """
    Detect the reference genome a genomic file is expressed against.

    Structured header evidence first, and for the compressed formats *only*
    structured header evidence: `samtools view -H` for BAM/CRAM/SAM, the
    `##reference=` line for VCF (through gzip when bgzipped). The raw-bytes
    token scan that used to run first is now the last resort, and only over a
    buffer that is actually text -- see looks_like_text().

    Returns `default_reference` when nothing conclusive was found. Callers must
    treat that as "no answer" rather than as a detection: a wrong answer here
    means an analysis against the wrong coordinates, which is worse than no
    answer at all.
    """
    try:
        logger.info(f"Attempting to detect reference genome from file: {file_path}")
        # stored_extension(), not os.path.splitext()[1]: file_path is built from a
        # safe_upload_name() result, so a bgzipped VCF gave `.gz` here and the
        # `.vcf.gz` branch below could never run for the one format it names.
        file_ext = stored_extension(os.path.basename(file_path))
        gzipped_vcf = file_ext == '.vcf.gz'

        # For BAM/CRAM/SAM the header is the evidence, and it is the *first*
        # thing consulted -- not a fallback for when a text scan over BGZF
        # "failed". BAM and CRAM are compressed containers, so the scan could
        # only ever produce noise over them, and this is the main upload path.
        if file_ext in ['.bam', '.cram', '.sam']:
            try:
                logger.info(f"Reading the alignment header with samtools")
                # Use samtools to get the header. List argv, not shell=True: file_path
                # is built from an uploaded filename, and the conversion routes now
                # call this function, so a name like `a;rm -rf /.cram` would otherwise
                # reach /bin/sh.
                result = subprocess.run(
                    ["samtools", "view", "-H", file_path],
                    capture_output=True,
                    text=True,
                )
                if result.returncode == 0:
                    detected = reference_from_sam_header(result.stdout)
                    if detected:
                        return detected
                    logger.info("The alignment header does not name a known assembly")
                else:
                    logger.warning(
                        f"samtools could not read the header (rc={result.returncode})"
                    )
            except Exception as e:
                logger.warning(f"Samtools detection failed: {str(e)}")

            # Deliberately no raw-bytes fallback for these three. A BAM or CRAM
            # whose header samtools cannot read is not a file to guess about.
            logger.warning(f"Could not determine reference genome, using default: {default_reference}")
            return default_reference

        # For VCF files, check header lines explicitly
        if file_ext in ['.vcf', '.vcf.gz']:
            try:
                # Open as text; through gzip when the VCF is bgzipped, which is
                # the whole reason this branch was unreachable before -- plain
                # open() on deflate output yields nothing that starts with '#'.
                opener = gzip.open if gzipped_vcf else open
                with opener(file_path, 'rt', errors='ignore') as f:
                    for line in f:
                        if not line.startswith('#'):
                            break
                        # Look for reference in header lines
                        if '##reference=' in line:
                            ref_field = line.strip().split('=')[1]
                            if any(x in ref_field for x in ['GRCh38', 'hg38']):
                                logger.info(f"Detected hg38 from VCF header reference field")
                                return 'hg38'
                            elif any(x in ref_field for x in ['GRCh37', 'hg19']):
                                logger.info(f"Detected hg19 from VCF header reference field") 
                                return 'hg19'
            except Exception as e:
                logger.warning(f"VCF header parsing failed: {str(e)}")

        else:
            # Last resort, for a format with no structured reader here (.bcf, or
            # an upload whose name carried no allowlisted extension at all).
            #
            # Guarded twice over what it used to be: it never runs for a format
            # whose header was read properly above, and it never runs over bytes
            # that are not text, so it can no longer answer from deflate output.
            # `b38`/`b37` additionally need word boundaries -- unanchored, three
            # characters is not a token, it is a substring.
            try:
                logger.info(f"Falling back to a text scan of the first 10 KiB")
                with open(file_path, 'rb') as f:
                    blob = f.read(10240)

                if looks_like_text(blob):
                    # errors='ignore' only for the scan itself: looks_like_text()
                    # has already made the is-this-text decision strictly, so all
                    # this can drop is a character the 10 KiB read cut in half.
                    header = blob.decode('utf-8', errors='ignore')
                    if 'GRCh38' in header or 'hg38' in header or re.search(r'\bb38\b', header):
                        logger.info(f"Detected hg38/GRCh38 reference via text search")
                        return 'hg38'
                    if 'GRCh37' in header or 'hg19' in header or re.search(r'\bb37\b', header):
                        logger.info(f"Detected hg19/GRCh37 reference via text search")
                        return 'hg19'
                    logger.info(f"Text scan did not find reference genome information")
                else:
                    logger.info(
                        f"First 10 KiB is not text, so it carries no readable header; "
                        f"not guessing a reference from compressed bytes"
                    )
            except Exception as e:
                logger.warning(f"Text scan failed: {str(e)}")

        # If we can't determine, return default
        logger.warning(f"Could not determine reference genome, using default: {default_reference}")
        return default_reference
    except Exception as e:
        logger.error(f"Error detecting reference genome: {str(e)}")
        return default_reference

@app.post("/variant-call")
async def variant_call(
    file: UploadFile = File(...),
    reference_genome: str = Form("hg38"),
    regions: Optional[str] = Form(None),
    job_id: Optional[str] = Form(None),  # Zaro Job PK for JobClient
    test_mode: bool = Form(False),
    patient_id: Optional[str] = Form(None),
    step_name: Optional[str] = Form("gatk_variant_calling")
):
    """
    Start a variant calling job using GATK HaplotypeCaller

    This endpoint starts an asynchronous GATK job and returns a job ID
    that can be used to check the status of the job.
    """
    try:
        local_job_id = str(uuid.uuid4())
        logger.info(f"Generated local GATK call id: {local_job_id}")
        zaro_job_id = job_id  # Form value; may be None

        if file.filename == '':
            logger.error("No filename specified in request")
            raise HTTPException(status_code=400, detail="No filename specified")

        logger.info(f"Job {local_job_id}: Request received - File: {file.filename}, Reference: {reference_genome}, Regions: {regions}")

        # Initialize job client if Zaro Job PK is provided
        job_client = None
        if zaro_job_id:
            try:
                job_client = JobClient(job_id=zaro_job_id, step_name=step_name)
                
                # Check if job has been cancelled before starting
                if await job_client.is_job_cancelled():
                    logger.info(f"Job {zaro_job_id} is cancelled, aborting GATK processing")
                    return {"success": False, "error": "Workflow has been cancelled"}
                
                await job_client.start_step("Starting GATK variant calling")
            except Exception as e:
                logger.warning(f"Failed to initialize workflow client: {e}")
                job_client = None

        # Save uploaded file to a temporary directory. The stored name is rebuilt
        # from parts this module controls -- the uploaded one reaches three separate
        # subprocess call sites (detect_reference, samtools index, HaplotypeCaller)
        # and is attacker-controlled. file.filename is still used for the log lines
        # and JobClient messages below, so the original is not lost to an operator.
        original_filename = file.filename
        filename = safe_upload_name(original_filename, local_job_id)
        input_dir = tempfile.mkdtemp(dir=TEMP_DIR)
        input_path = os.path.join(input_dir, filename)
        output_path = os.path.join(input_dir, f"{stored_stem(filename)}.vcf")

        if filename != original_filename:
            logger.info(
                f"Job {local_job_id}: storing upload {original_filename!r} as {filename!r}"
            )

        logger.info(f"Job {local_job_id}: Saving file to {input_path}")
        # Chunked for the same reason as the CRAM/SAM routes: a whole-genome BAM
        # does not fit as a single in-memory `bytes`, and the old single
        # `f.write(await file.read())` blocked the event loop for the whole read.
        with open(input_path, "wb") as f:
            while chunk := await file.read(UPLOAD_CHUNK_BYTES):
                f.write(chunk)
        logger.info(f"Job {local_job_id}: Saved uploaded file to {input_path}")
        
        # Update workflow with file information
        if job_client:
            file_size = os.path.getsize(input_path)
        
        # Check if file exists
        if not os.path.exists(input_path):
            logger.error(f"Job {local_job_id}: Failed to save uploaded file to {input_path}")
            if job_client:
                await job_client.fail_step(f"Failed to save uploaded file to {input_path}", {
                    "error_type": "file_save_error",
                    "input_path": input_path
                })
            raise HTTPException(status_code=500, detail=f"Failed to save uploaded file to {input_path}")
        
        # Log file details
        file_size = os.path.getsize(input_path)
        logger.info(f"Job {local_job_id}: File saved: {input_path}, size: {file_size} bytes")
        
        # Auto-detect reference genome for all genomic file types. The extension
        # comes from stored_extension(), not os.path.splitext(): splitext returns
        # `.gz` for a `.vcf.gz` name, which matches nothing in this list, so
        # bgzipped VCFs silently skipped detection.
        #
        # Detection is still allowed to override reference_genome, and that is a
        # deliberate choice rather than an oversight. The form field cannot be
        # trusted as an explicit statement: it is declared `Form("hg38")`, and
        # pipelines/pgx/main.nf always sends *something* for it, so this service
        # cannot tell a user's considered choice from a default that was never
        # touched. The file's own header, by contrast, describes the coordinate
        # system the records are actually in. Between a header and a form
        # default, the header wins.
        #
        # What changed is that detect_reference() no longer answers from a
        # three-byte substring of compressed bytes -- BAM and CRAM go through
        # `samtools view -H` and the @SQ records, and there is no raw-bytes
        # fallback for them -- so an override now follows evidence rather than
        # noise. That is what makes keeping the override defensible.
        #
        # The comparison is on the FASTA each name resolves to, not on the name
        # and not on the assembly. Those three differ in ways that matter:
        #
        #   hg38 vs grch38 -> REFERENCE_PATHS gives the *same path string* for
        #       both (reference/grch38/ holds a symlink), so overriding one with
        #       the other is churn with no effect. Comparing names would do it.
        #   hg19 vs grch37 -> same assembly, two different FASTAs with different
        #       contig naming (`chr1` vs `1`). Aligning against the wrong one of
        #       that pair fails on incompatible contigs. Comparing *assemblies*
        #       would suppress this override, which is the one case where it is
        #       most needed -- and detect_reference() now reads the SN prefix
        #       precisely so it can tell them apart.
        #
        # "Would this change which file we align against?" is the question the
        # override is actually asking, so it is the one asked here.
        file_ext = stored_extension(filename)
        if file_ext in ['.bam', '.cram', '.sam', '.vcf', '.vcf.gz']:
            detected_reference = detect_reference(input_path, default_reference=reference_genome)
            requested_fasta = REFERENCE_PATHS.get((reference_genome or '').lower())
            detected_fasta = REFERENCE_PATHS.get((detected_reference or '').lower())
            if detected_fasta and detected_fasta != requested_fasta:
                logger.warning(f"Job {local_job_id}: Detected reference ({detected_reference}) differs from specified reference ({reference_genome})")
                logger.warning(f"Job {local_job_id}: Using detected reference: {detected_reference}")
                reference_genome = detected_reference
            elif detected_reference != reference_genome:
                logger.info(
                    f"Job {local_job_id}: detected {detected_reference} resolves to the "
                    f"same FASTA as the requested {reference_genome}; keeping the "
                    f"caller's choice"
                )

        # Validate reference genome
        if reference_genome not in REFERENCE_PATHS:
            logger.error(f"Job {local_job_id}: Unsupported reference genome: {reference_genome}")
            raise HTTPException(status_code=400, detail=f"Unsupported reference genome: {reference_genome}")

        reference_path = REFERENCE_PATHS[reference_genome]
        if not os.path.exists(reference_path):
            logger.error(f"Job {local_job_id}: Reference genome file not found: {reference_path}")
            raise HTTPException(status_code=500, detail=f"Reference genome file not found: {reference_path}")

        # Initialize job info
        jobs[local_job_id] = {
            "status": JOB_STATUS_PENDING,
            "progress": 0,
            "message": "Job initialized",
            "input_file": input_path,
            "output_file": None,
            "reference_genome": reference_genome,
            "regions": regions,
            "job_id": local_job_id,
            # The Zaro workflow's job id, distinct from the "job_id" key above
            # (this module's own local_job_id). Cancel matches on this one --
            # see cancel_workflow_job().
            "zaro_job_id": zaro_job_id,
            "patient_id": patient_id,
            "created_at": time.time(),
            "updated_at": time.time()
        }

        # Determine if it's a BAM/CRAM or VCF file. Same reason as above for
        # stored_extension(): with splitext, a `.vcf.gz` upload reported `.gz`,
        # missed both branches below and was rejected by the `else` as an
        # "Unsupported file format" -- despite safe_upload_name() having
        # deliberately preserved `.vcf.gz` so this branch could see it.
        file_ext = stored_extension(filename)

        if file_ext in ['.vcf', '.vcf.gz']:
            # If it's already a VCF, just return the path
            logger.info(f"Job {local_job_id}: File is already a VCF, returning directly")
            update_job_status(local_job_id, JOB_STATUS_COMPLETED, progress=100, 
                             message="File already contains variants",
                             output_file=input_path)
            
            # Complete workflow step for VCF files
            if job_client:
                await job_client.complete_step("File already contains variants", {
                    "file_type": file_ext,
                    "output_file": input_path
                })
            
            return {
                "job_id": local_job_id,
                "status": JOB_STATUS_COMPLETED,
                "progress": 100,
                "message": "File already contains variants",
                "output_file": input_path
            }

        elif file_ext in ['.bam', '.cram', '.sam']:
            logger.info(f"Job {local_job_id}: Starting processing for {file_ext} file")
            
            # Update workflow with processing start
            if job_client:
                await job_client.log_progress(f"Starting variant calling for {file_ext} file", {
                    "file_type": file_ext,
                    "reference_genome": reference_genome,
                    "regions": regions
                })
            
            # For BAM files, create an index first
            if file_ext == '.bam':
                # Update status to indexing first
                update_job_status(local_job_id, JOB_STATUS_PENDING, progress=5, 
                                 message="Starting BAM file indexing")
                
                # Start the processing in a background thread
                threading.Thread(
                    target=process_bam_file,
                    args=(local_job_id, input_path, output_path, reference_path, regions, zaro_job_id, patient_id),
                    daemon=True
                ).start()
            else:
                # For other formats, start variant calling directly
                update_job_status(local_job_id, JOB_STATUS_PENDING, progress=5, 
                                 message=f"Starting variant calling for {file_ext} file")
                
                # Start variant calling in a background thread
                def run_async_variant_calling():
                    # Wait for a variant-calling slot so concurrent jobs don't each
                    # launch a full-heap HaplotypeCaller at once (see the semaphore note).
                    with _variant_calling_semaphore:
                        asyncio.run(run_variant_calling(local_job_id, input_path, output_path, reference_path, regions, zaro_job_id, patient_id))

                threading.Thread(
                    target=run_async_variant_calling,
                    daemon=True
                ).start()

            return {
                "job_id": local_job_id,
                "status": JOB_STATUS_PENDING,
                "progress": 5,
                "message": f"Processing started for {file_ext} file"
            }

        else:
            logger.error(f"Job {local_job_id}: Unsupported file format: {file_ext}")
            if job_client:
                await job_client.fail_step(f"Unsupported file format: {file_ext}", {
                    "error_type": "unsupported_format",
                    "file_ext": file_ext
                })
            raise HTTPException(status_code=400, detail=f"Unsupported file format: {file_ext}")

    except Exception as e:
        logger.exception(f"Unexpected error in variant-call endpoint: {str(e)}")
        if job_client:
            await job_client.fail_step(f"Unexpected error: {str(e)}", {
                "error_type": "unexpected_error",
                "error_message": str(e)
            })
        raise HTTPException(status_code=500, detail=str(e))

def process_bam_file(local_job_id, input_path, output_path, reference_path, regions, zaro_job_id=None, patient_id=None):
    """Process a BAM file: first index it, then call variants"""
    try:
        # First, index the BAM file
        success, message = index_bam_file(local_job_id, input_path)
        
        if not success:
            logger.error(f"Job {local_job_id}: BAM indexing failed: {message}")
            update_job_status(local_job_id, JOB_STATUS_ERROR, progress=100, 
                             message=f"BAM indexing failed: {message}",
                             error=message)
            return
            
        # If indexing succeeded, continue with variant calling. Indexing above is
        # light; gate only the heavy HaplotypeCaller run on a variant-calling slot.
        logger.info(f"Job {local_job_id}: BAM indexing completed, proceeding to variant calling")
        with _variant_calling_semaphore:
            asyncio.run(run_variant_calling(local_job_id, input_path, output_path, reference_path, regions, zaro_job_id, patient_id))
        
    except Exception as e:
        logger.exception(f"Job {local_job_id}: Error in BAM file processing: {str(e)}")
        update_job_status(local_job_id, JOB_STATUS_ERROR, progress=100, 
                         message=f"Error in BAM file processing",
                         error=str(e))

@app.get("/job/{job_id}")
async def job_status(job_id: str):
    """Get the status of a variant calling job with enhanced details"""
    if job_id not in jobs:
        logger.warning(f"Job status request for unknown job: {job_id}")
        raise HTTPException(status_code=404, detail="Job not found")

    job = jobs[job_id]
    response = {
        "job_id": job_id,
        "status": job.get("status"),
        "progress": job.get("progress"),
        "message": job.get("message"),
        "created_at": job.get("created_at"),
        "updated_at": job.get("updated_at"),
    }

    if job.get("status") == JOB_STATUS_COMPLETED:
        response["output_file"] = job.get("output_file")
        
        # Include extras if available
        if "extras" in job:
            response["extras"] = job.get("extras")
            
    elif job.get("status") == JOB_STATUS_ERROR:
        response["error"] = job.get("error", "Unknown error")

    logger.info(f"Job status request for job {job_id}: {job.get('status')}, progress: {job.get('progress')}%")
    return response

_dictionary_lock = threading.Lock()


def ensure_sequence_dictionary(fasta_path):
    """Create `<fasta>.dict` beside `fasta_path` if it is missing. Best effort, never raises.

    Called where a GATK/Picard tool is about to be handed the reference, not only at
    startup. On a fresh install this container starts as soon as genome-downloader
    answers /health -- long before the FASTAs exist -- so the startup pass alone found
    nothing, created nothing, and every tool that needs the dictionary (LiftoverVcf,
    HaplotypeCaller, GenotypeGVCFs) failed until someone restarted the container.
    The lock keeps two concurrent jobs from both writing the same .dict. On failure
    it logs and returns False; the tool's own "must have an associated Dictionary"
    error is then the one the job reports.
    """
    dict_path = os.path.splitext(fasta_path)[0] + '.dict'
    if os.path.exists(dict_path):
        return True
    with _dictionary_lock:
        if os.path.exists(dict_path):
            return True
        logger.info(f"Creating sequence dictionary at {dict_path}")
        try:
            subprocess.run(
                ["gatk", "CreateSequenceDictionary", "-R", fasta_path],
                check=True, capture_output=True, text=True,
            )
            logger.info(f"Created sequence dictionary at {dict_path}")
            return True
        except Exception as e:
            logger.error(f"Failed to create sequence dictionary for {fasta_path}: {str(e)}")
            return False


def ensure_reference_dictionaries():
    """Check if GATK dictionaries exist for reference genomes and create them if needed"""
    for genome_name, fasta_path in REFERENCE_PATHS.items():
        if os.path.exists(fasta_path):
            ensure_sequence_dictionary(fasta_path)
        else:
            logger.warning(f"Reference genome {genome_name} not found at {fasta_path}")

@app.get("/diagnostic")
async def diagnostic():
    """Provide a comprehensive diagnostic overview of the GATK API service"""
    try:
        # Collect system information
        system_info = {
            "python_version": sys.version,
            "platform": sys.platform,
            "processor": platform.processor(),
            "cpu_count": os.cpu_count(),
            "memory": psutil.virtual_memory()._asdict() if 'psutil' in sys.modules else "psutil not available",
            "filesystem": {path: {"free": shutil.disk_usage(path).free, "total": shutil.disk_usage(path).total} 
                         for path in ["/data", "/tmp", "/app"] if os.path.exists(path)},
            "environment_variables": {k: v for k, v in os.environ.items() 
                                      if not k.lower() in ["password", "secret", "key", "token"]},
        }
        
        # Collect GATK information
        gatk_info = {}
        try:
            result = subprocess.run(["gatk", "--version"], capture_output=True, text=True, timeout=10)
            gatk_info["version"] = result.stdout.strip()
            gatk_info["status"] = "available"
        except Exception as e:
            gatk_info["status"] = "error"
            gatk_info["error"] = str(e)
        
        # Reference genome information
        reference_info = {}
        for name, path in REFERENCE_PATHS.items():
            reference_info[name] = {
                "path": path,
                "exists": os.path.exists(path),
                "size": os.path.getsize(path) if os.path.exists(path) else None,
                "dict_path": os.path.splitext(path)[0] + '.dict',
                "dict_exists": os.path.exists(os.path.splitext(path)[0] + '.dict')
            }
            
        # Jobs information
        jobs_info = {
            "total": len(jobs),
            "by_status": {},
            "recent_jobs": []
        }
        
        # Count jobs by status
        for job in jobs.values():
            status = job.get("status", "unknown")
            if status not in jobs_info["by_status"]:
                jobs_info["by_status"][status] = 0
            jobs_info["by_status"][status] += 1
            
        # Get 5 most recent jobs
        recent_jobs = sorted(
            [(job_id, job.get("updated_at", 0)) for job_id, job in jobs.items()],
            key=lambda x: x[1],
            reverse=True
        )[:5]
        
        for job_id, _ in recent_jobs:
            if job_id in jobs:
                job_data = jobs[job_id].copy()
                # Remove potentially large data
                if "output_file" in job_data and job_data["output_file"]:
                    job_data["output_file_exists"] = os.path.exists(job_data["output_file"])
                    job_data["output_file_size"] = os.path.getsize(job_data["output_file"]) if os.path.exists(job_data["output_file"]) else None
                    job_data["output_file"] = os.path.basename(job_data["output_file"])
                
                if "input_file" in job_data and job_data["input_file"]:
                    job_data["input_file_exists"] = os.path.exists(job_data["input_file"])
                    job_data["input_file_size"] = os.path.getsize(job_data["input_file"]) if os.path.exists(job_data["input_file"]) else None
                    job_data["input_file"] = os.path.basename(job_data["input_file"])
                    
                jobs_info["recent_jobs"].append({
                    "job_id": job_id,
                    "data": job_data
                })
        
        return {
            "timestamp": time.time(),
            "status": "running",
            "uptime": time.time() - app_start_time,
            "system": system_info,
            "gatk": gatk_info,
            "reference_genomes": reference_info,
            "jobs": jobs_info,
            "routes": [{"endpoint": route.name, "methods": list(route.methods), "path": route.path} 
                      for route in app.routes]
        }
    except Exception as e:
        logger.exception(f"Error in diagnostic endpoint: {str(e)}")
        return {
            "status": "error",
            "timestamp": time.time(),
            "error": str(e),
            "traceback": traceback.format_exc() if 'traceback' in sys.modules else "traceback not available"
        }

# Uploads are streamed to disk in chunks of this size rather than read into memory.
UPLOAD_CHUNK_BYTES = 8 * 1024 * 1024

# `samtools sort` budget. Deliberately small: this container's memory limit is shared
# with a GATK Java heap sized by MAX_MEMORY (20g by default), so a conversion must
# never be able to starve a concurrent variant-calling run. -m is per thread, so the
# ceiling is roughly SORT_THREADS x SORT_MEMORY -- ~2.3 GiB at these defaults.
# 768M is samtools' own default; both are env-overridable for a bigger host.
SORT_MEMORY = os.environ.get("SAMTOOLS_SORT_MEMORY", "768M")
SORT_THREADS = os.environ.get("SAMTOOLS_SORT_THREADS", "2")

# asyncio.to_thread() hands the call to the loop's default executor, whose own cap
# is min(32, os.cpu_count() + 4) workers -- not this container's memory. Each worker
# running convert_to_indexed_bam() can drive a `samtools sort` at up to roughly
# SORT_THREADS x SORT_MEMORY (~2.3 GiB at the defaults above); the executor handing
# out anywhere near its own 32-worker ceiling would multiply that past this
# container's limit, which is shared with a GATK Java heap sized by MAX_MEMORY (20g
# by default). This semaphore caps how many of those to_thread calls may run at
# once, independently of the executor's own worker count. Small by default and
# env-overridable for a bigger host.
TO_THREAD_CONCURRENCY_LIMIT = int(os.environ.get("TO_THREAD_CONCURRENCY_LIMIT", "2"))
_to_thread_semaphore = asyncio.Semaphore(TO_THREAD_CONCURRENCY_LIMIT)

# /variant-call runs GATK HaplotypeCaller in its own daemon thread with its own event
# loop (asyncio.run), so the loop-bound _to_thread_semaphore above cannot reach it and
# concurrent requests would each spawn a HaplotypeCaller with a full Java heap
# (MAX_MEMORY, 20g by default) -> OOM. This is a threading.Semaphore (loop-agnostic, so
# it works across those per-job threads) capping how many variant-calling jobs run at
# once; the default is 1 given the heap size, env-overridable for a bigger host.
GATK_VARIANT_CALL_CONCURRENCY = int(
    os.environ.get("GATK_VARIANT_CALL_CONCURRENCY", "1")
)
_variant_calling_semaphore = threading.Semaphore(GATK_VARIANT_CALL_CONCURRENCY)


def _discard_output(path):
    """Delete an untrustworthy conversion output. Best effort, never raises."""
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError as exc:
        logger.warning(f"Could not remove {path}: {exc}")


def _cleanup_dir(path):
    """Remove a scratch directory and everything under it. Never raises."""
    if path:
        shutil.rmtree(path, ignore_errors=True)


def _safe_scope(value, fallback):
    """Sanitise a caller-supplied id before it becomes a directory name.

    job_id and patient_id arrive as multipart form fields, so they cannot be joined
    into a path unchecked.
    """
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "", str(value or "")).strip(".")
    return cleaned or fallback


def conversion_output_dir(local_job_id, job_id=None, patient_id=None):
    """Return the directory a converted BAM must be written to.

    Not this container's /tmp. The caller is a Nextflow process running in the
    nextflow container, which links `bam_path` by path; the only filesystem both
    containers share is the ./data bind mount (`/data` in each). A BAM under
    TMPDIR=/tmp/gatk_temp lives on this container's private writable layer and is
    unreadable to the caller, so reporting it as a success would repeat the defect
    this module was fixed for in a subtler form. pypgx already follows this
    convention -- its TEMP_DIR is DATA_DIR/'temp' for the same reason.

    Scoped by the Zaro job id where there is one, because
    app/services/cleanup_service.py already reaps /data/results/{job_id}.
    """
    scope = _safe_scope(job_id, _safe_scope(patient_id, ""))
    parts = [DATA_DIR, "results"]
    if scope:
        parts.append(scope)
    parts.append(local_job_id)
    output_dir = os.path.join(*parts)
    os.makedirs(output_dir, exist_ok=True)
    return output_dir


# Things samtools can say on stderr while still exiting 0, which must nonetheless
# sink the conversion. htslib downgrades some genuinely corrupting conditions to a
# warning -- anything about the reference above all, since a CRAM decoded against the
# wrong or an unfetchable reference yields real-looking records with wrong bases.
STDERR_FATAL_MARKERS = (
    ("[e::", "an htslib error"),
    ("reference", "a reference problem"),
    ("@sq", "a sequence-dictionary problem"),
    ("md5", "a reference checksum problem"),
    ("truncat", "a truncated file"),
    ("corrupt", "a corrupt file"),
)


def _fatal_stderr(stderr):
    """Return a description of the fatal complaint in `stderr`, or None if benign."""
    haystack = (stderr or "").lower()
    for marker, description in STDERR_FATAL_MARKERS:
        if marker in haystack:
            return description
    return None


def _looks_like_bam(path):
    """A real BAM is BGZF-framed, so it opens with the gzip magic bytes.

    One 2-byte read is cheap insurance against the failure this module used to ship:
    a 21-byte ASCII string saved as `.bam` and carried through the whole pipeline.
    """
    try:
        with open(path, "rb") as handle:
            return handle.read(2) == b"\x1f\x8b"
    except OSError:
        return False


def run_samtools_conversion(job_label, argv, output_bam):
    """Run a samtools conversion (`view -b` or `sort`) and prove it made a real BAM.

    Every failure path raises HTTPException *and* removes the output, so a caller
    that returns normally can promise `output_bam` exists and is a BAM. No endpoint
    in this module may answer `success: true` over a file samtools did not write
    (BACKLOG 0 / 51 / 113 / 115).

    `argv` is a list, never a shell string: an uploaded filename reaches this
    command line and must not be re-parsed by /bin/sh.

    Returns:
        int: size of the produced BAM in bytes.
    """
    logger.info(f"Job {job_label}: running {' '.join(argv)}")
    try:
        result = subprocess.run(argv, capture_output=True, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        _discard_output(output_bam)
        message = f"samtools could not be executed - check container configuration ({exc})"
        logger.error(f"Job {job_label}: {message}")
        raise HTTPException(status_code=500, detail=message)

    stderr = (result.stderr or b"").decode("utf-8", errors="replace").strip()

    if result.returncode != 0:
        _discard_output(output_bam)
        message = f"{argv[1]} failed with exit code {result.returncode}: {stderr}"
        logger.error(f"Job {job_label}: {message}")
        raise HTTPException(status_code=500, detail=message)

    fatal = _fatal_stderr(stderr)
    if fatal:
        _discard_output(output_bam)
        message = (
            f"samtools {argv[1]} exited 0 but reported {fatal}: {stderr}. "
            "Refusing to treat this output as a valid conversion."
        )
        logger.error(f"Job {job_label}: {message}")
        raise HTTPException(status_code=500, detail=message)

    if not os.path.exists(output_bam) or os.path.getsize(output_bam) == 0:
        _discard_output(output_bam)
        message = f"samtools {argv[1]} exited 0 but wrote no BAM to {output_bam}: {stderr}"
        logger.error(f"Job {job_label}: {message}")
        raise HTTPException(status_code=500, detail=message)

    if not _looks_like_bam(output_bam):
        _discard_output(output_bam)
        message = f"samtools {argv[1]} produced {output_bam}, which is not a BGZF-framed BAM"
        logger.error(f"Job {job_label}: {message}")
        raise HTTPException(status_code=500, detail=message)

    # The magic bytes only prove BGZF framing -- a bgzipped VCF would pass. quickcheck
    # parses the BAM header and verifies the EOF block, so it also catches a run that
    # died halfway and left a plausible-looking truncated file.
    try:
        check = subprocess.run(
            ["samtools", "quickcheck", "-v", output_bam],
            capture_output=True,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        _discard_output(output_bam)
        message = f"could not verify {output_bam} with samtools quickcheck ({exc})"
        logger.error(f"Job {job_label}: {message}")
        raise HTTPException(status_code=500, detail=message)

    if check.returncode != 0:
        _discard_output(output_bam)
        complaint = (
            (check.stdout or b"") + b" " + (check.stderr or b"")
        ).decode("utf-8", errors="replace").strip()
        message = f"samtools quickcheck rejected {output_bam}: {complaint}"
        logger.error(f"Job {job_label}: {message}")
        raise HTTPException(status_code=500, detail=message)

    if stderr:
        logger.warning(f"Job {job_label}: samtools stderr: {stderr}")

    size = os.path.getsize(output_bam)
    logger.info(f"Job {job_label}: wrote {output_bam} ({size} bytes)")
    return size


def verify_reference_matches(job_label, input_path, reference_genome):
    """Reject a CRAM whose header disagrees with the reference the caller asked for.

    `reference_genome` is a user-supplied form field that reaches this service
    unvalidated (app/api/routes/upload_router.py takes it from the upload form and
    passes it through Nextflow). Everything upstream only checks that the named
    reference *exists*, never that it is the right one for this file -- so an hg19
    CRAM converted against the hg38 FASTA is the one remaining way this module can
    produce a wrong BAM rather than no BAM.

    In practice htslib usually errors out on its own, because the @SQ SN/LN records
    will not match. That is not guaranteed though -- M5 is optional in SAM -- so this
    is a deliberate belt-and-braces check in front of it.

    Inconclusive detection is not an error: detect_reference() only recognises a
    couple of assemblies, and refusing everything it cannot name would break
    legitimate conversions.
    """
    detected = detect_reference(input_path, default_reference=None)
    if not detected:
        logger.info(f"Job {job_label}: reference not determinable from header; proceeding")
        return

    wanted_build = REFERENCE_BUILDS.get((reference_genome or "").lower())
    detected_build = REFERENCE_BUILDS.get(detected.lower())
    if not wanted_build or not detected_build or wanted_build == detected_build:
        logger.info(f"Job {job_label}: header reference {detected} agrees with {reference_genome}")
        return

    message = (
        f"Reference mismatch: the file's header indicates {detected} "
        f"({detected_build}) but the request asked for {reference_genome} "
        f"({wanted_build}). Converting against the wrong reference produces a BAM "
        f"with incorrect coordinates, so this is refused rather than converted."
    )
    logger.error(f"Job {job_label}: {message}")
    raise HTTPException(status_code=400, detail=message)


def _sq_m5s(header_text):
    """{contig: M5 or None} from the @SQ lines of a SAM header or a .dict file."""
    contigs = {}
    for line in header_text.splitlines():
        if not line.startswith("@SQ"):
            continue
        fields = dict(f.split(":", 1) for f in line.split("\t")[1:] if ":" in f)
        if "SN" in fields:
            contigs[fields["SN"]] = fields.get("M5")
    return contigs


def cram_reference_conflicts(cram_sq, contigs_with_reads, reference_sq):
    """Contigs that hold reads but cannot be decoded against this reference.

    A contig counts when it is missing from the reference, or when both the CRAM and
    the reference carry an M5 and they differ. A contig with no reads is never
    decoded, so its M5 does not matter, and neither does a missing M5 (it is
    optional in SAM): htslib has nothing to compare against there either.
    """
    conflicts = []
    for contig in contigs_with_reads:
        if contig not in reference_sq:
            conflicts.append(f"{contig} (not in the reference)")
            continue
        wanted, have = cram_sq.get(contig), reference_sq.get(contig)
        if wanted and have and wanted.lower() != have.lower():
            conflicts.append(f"{contig} (M5 {wanted[:8]}, reference {have[:8]})")
    return conflicts


def _ref_path_file(template, md5):
    """One REF_PATH entry expanded for an MD5 the way htslib expands it: each %Ns
    takes the next N characters, %s the rest (so %2s/%2s/%s is ab/cd/ef...)."""
    rest = [md5]

    def take(match):
        n = int(match.group(1)) if match.group(1) else None
        piece, rest[0] = (rest[0][:n], rest[0][n:]) if n else (rest[0], "")
        return piece

    return re.sub(r"%(\d*)s", take, template)


def ref_path_has(md5, ref_path=None):
    """True when htslib's REF_PATH resolves this MD5 to a local sequence file.

    compose.yml points REF_PATH at /reference/ref_cache, which the genome downloader
    fills with the sequences of the GRCh38 builds CRAMs are commonly written
    against, keyed by MD5. Only local entries count; this install sets no URL.
    """
    if ref_path is None:
        ref_path = os.environ.get("REF_PATH", "")
    for entry in ref_path.split(":"):
        if not entry or entry in ("http", "https", "ftp") or entry.startswith("//"):
            continue
        if os.path.isfile(_ref_path_file(entry, md5.lower())):
            return True
    return False


def verify_cram_reference_md5(job_label, input_path, reference_path):
    """Choose what to decode a CRAM with, or refuse one nothing here can decode.

    Returns None to decode through REF_PATH's reference cache (htslib finds each
    sequence by the M5 the CRAM records), or reference_path to decode against the
    staged FASTA. The cache is used when it holds every contig with reads: then the
    CRAM decodes with exactly the sequences it was written against, whichever
    GRCh38 build that was. Otherwise the staged FASTA, when its M5s agree.

    verify_reference_matches() catches the wrong build. This catches the wrong FASTA
    of the right build, which it cannot: two GRCh38 FASTAs share every contig name
    and length, so htslib only notices when it reaches the first slice whose MD5
    disagrees, minutes into the decode. It is the common case here. The hg38 the
    genome-downloader stages is UCSC's hg38.fa.gz, which writes IUPAC codes as N, so
    18 primary chromosomes differ in MD5 from the GRCh38 analysis sets Broad, the
    1000 Genomes Project and NYGC align to, and it has none of their 2,911 decoy, HLA
    and EBV contigs. A 1000 Genomes 30x CRAM failed at chr1:248,747,869 after five
    minutes, and again on Nextflow's retry.

    Only contigs that actually hold reads are compared, from `samtools idxstats` on
    an index built here: indexing reads container headers, not sequence, so it needs
    no reference. On a 16 GB CRAM that took 18 s on an idle NVMe disk and under two
    minutes beside another job's I/O, against five minutes per failed decode.
    Anything that cannot be established (an unreadable header, a failed index, no
    .dict that can be made) is logged and the staged FASTA is used, so htslib
    remains the final word.
    """
    def samtools(*args):
        try:
            result = subprocess.run(["samtools", *args], capture_output=True, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning(f"Job {job_label}: samtools {args[0]} failed ({exc}); skipping the CRAM M5 check")
            return None
        if result.returncode != 0:
            stderr = (result.stderr or b"").decode("utf-8", errors="replace").strip()
            logger.warning(f"Job {job_label}: samtools {args[0]} failed ({stderr}); skipping the CRAM M5 check")
            return None
        return (result.stdout or b"").decode("utf-8", errors="replace")

    header = samtools("view", "-H", input_path)
    if header is None or samtools("index", input_path) is None:
        return reference_path
    stats = samtools("idxstats", input_path)
    if stats is None:
        return reference_path

    contigs_with_reads = []
    for line in stats.splitlines():
        fields = line.split("\t")
        if len(fields) >= 4 and fields[0] != "*" and int(fields[2]) + int(fields[3]) > 0:
            contigs_with_reads.append(fields[0])

    cram_sq = _sq_m5s(header)
    uncached = [c for c in contigs_with_reads if not (cram_sq.get(c) and ref_path_has(cram_sq[c]))]
    if contigs_with_reads and not uncached:
        logger.info(
            f"Job {job_label}: all {len(contigs_with_reads)} contigs with reads are in the "
            f"reference cache; decoding with the sequences the CRAM was written against"
        )
        return None

    # The cache misses some: decode against the staged FASTA if its M5s agree. Its
    # .dict holds them; /cram-to-bam can be the first thing on a fresh install to
    # need one, and without it this check used to be skipped.
    dict_path = os.path.splitext(reference_path)[0] + ".dict"
    if not ensure_sequence_dictionary(reference_path) or not os.path.exists(dict_path):
        logger.info(f"Job {job_label}: no {dict_path}; skipping the CRAM M5 check")
        return reference_path
    with open(dict_path, encoding="utf-8", errors="replace") as handle:
        reference_sq = _sq_m5s(handle.read())

    conflicts = cram_reference_conflicts(cram_sq, contigs_with_reads, reference_sq)
    if not conflicts:
        logger.info(f"Job {job_label}: CRAM M5s agree with {reference_path} on every contig with reads")
        return reference_path

    shown = ", ".join(conflicts[:5]) + (f", and {len(conflicts) - 5} more" if len(conflicts) > 5 else "")
    message = (
        f"This CRAM was written against a GRCh38 FASTA this install does not have: "
        f"{len(conflicts)} contig(s) holding reads cannot be decoded with the staged "
        f"{reference_path} ({shown}), and {len(uncached)} of them are not in the "
        f"reference cache, which holds UCSC hg38 and the 1000 Genomes GRCh38 analysis "
        f"set with decoys and HLA once the genome downloader has built it. A CRAM can "
        f"only be read with the exact sequence it was compressed against. Convert it "
        f"to BAM with its own reference (samtools view -b -T <that FASTA>) and upload "
        f"the BAM, which needs no reference to read."
    )
    logger.error(f"Job {job_label}: {message}")
    raise HTTPException(status_code=400, detail=message)


def read_sort_order(job_label, input_path, reference_path=None):
    """Return the `@HD SO:` value from a SAM/CRAM header, or None if it does not say.

    `samtools view -H` reads the header and stops, so this stays cheap even on a
    whole-genome CRAM -- which is the point: it lets an already-coordinate-sorted
    input skip the sort entirely.

    Any failure returns None, which callers treat as "not known to be sorted" and
    therefore sort. Guessing "sorted" here would produce an unindexable BAM.
    """
    argv = ["samtools", "view", "-H"]
    if reference_path:
        argv += ["-T", reference_path]
    argv.append(input_path)

    try:
        result = subprocess.run(argv, capture_output=True, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning(f"Job {job_label}: could not read header ({exc}); assuming unsorted")
        return None

    if result.returncode != 0:
        stderr = (result.stderr or b"").decode("utf-8", errors="replace").strip()
        logger.warning(f"Job {job_label}: header read failed ({stderr}); assuming unsorted")
        return None

    header = (result.stdout or b"").decode("utf-8", errors="replace")
    for line in header.splitlines():
        if not line.startswith("@HD"):
            continue
        for field in line.split("\t")[1:]:
            if field.startswith("SO:"):
                return field[3:].strip()
        return None
    return None


def index_output_bam(job_label, output_bam):
    """Index the converted BAM, or delete it and raise.

    Indexing requires coordinate-sorted input, so this doubles as the final proof
    that the sort decision above was right. Every downstream consumer -- PyPGx,
    GATK HaplotypeCaller, OptiType-from-BAM -- wants an indexed BAM, so handing back
    an unindexed one would be another success over an unusable file.

    Deliberately not reusing index_bam_file(): that one drives the in-memory `jobs`
    tracker these conversions are not registered in (every update would log a
    warning), and it shells out with shell=True on a path built from an uploaded
    filename.
    """
    index_path = f"{output_bam}.bai"
    argv = ["samtools", "index", output_bam]
    logger.info(f"Job {job_label}: running {' '.join(argv)}")

    try:
        result = subprocess.run(argv, capture_output=True, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        _discard_output(output_bam)
        message = f"samtools index could not be executed ({exc})"
        logger.error(f"Job {job_label}: {message}")
        raise HTTPException(status_code=500, detail=message)

    if result.returncode != 0:
        stderr = (result.stderr or b"").decode("utf-8", errors="replace").strip()
        _discard_output(index_path)
        _discard_output(output_bam)
        message = f"samtools index failed with exit code {result.returncode}: {stderr}"
        logger.error(f"Job {job_label}: {message}")
        raise HTTPException(status_code=500, detail=message)

    if not os.path.exists(index_path):
        _discard_output(output_bam)
        message = f"samtools index exited 0 but wrote no index at {index_path}"
        logger.error(f"Job {job_label}: {message}")
        raise HTTPException(status_code=500, detail=message)

    logger.info(f"Job {job_label}: indexed {output_bam}")
    return index_path


def count_mapped_and_unmapped(job_label, output_bam, index_path):
    """Return (mapped, unmapped) read counts for an indexed BAM.

    Reads `samtools idxstats`, which answers from the .bai rather than by streaming
    the BAM, so this is cheap even on a whole genome.

    Zero is treated as fatal by the caller. A header-only BAM passes every other gate
    here -- non-empty, BGZF-framed, quickcheck-clean, indexable -- and then reads
    downstream as "no variants found" rather than "the input was empty". Those are
    very different clinical statements, and this pipeline has no legitimate use for
    an empty alignment: the input is a patient's sequencing data, so zero records
    means a truncated or wrong upload, never a real negative result.
    """
    argv = ["samtools", "idxstats", output_bam]
    try:
        result = subprocess.run(argv, capture_output=True, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        _discard_output(index_path)
        _discard_output(output_bam)
        message = f"could not count records in {output_bam} ({exc})"
        logger.error(f"Job {job_label}: {message}")
        raise HTTPException(status_code=500, detail=message)

    if result.returncode != 0:
        stderr = (result.stderr or b"").decode("utf-8", errors="replace").strip()
        _discard_output(index_path)
        _discard_output(output_bam)
        message = f"samtools idxstats failed with exit code {result.returncode}: {stderr}"
        logger.error(f"Job {job_label}: {message}")
        raise HTTPException(status_code=500, detail=message)

    mapped = unmapped = 0
    for line in (result.stdout or b"").decode("utf-8", errors="replace").splitlines():
        fields = line.split("\t")
        if len(fields) < 4:
            continue
        try:
            # The trailing '*' row carries unplaced reads.
            row_mapped, row_unmapped = int(fields[2]), int(fields[3])
        except ValueError:
            continue
        mapped += row_mapped
        unmapped += row_unmapped
    return mapped, unmapped


def count_records(job_label, output_bam, index_path):
    """Return the number of alignment records in an indexed BAM, mapped or not."""
    return sum(count_mapped_and_unmapped(job_label, output_bam, index_path))


def convert_to_indexed_bam(job_label, input_path, output_bam, work_dir, reference_path=None):
    """Convert SAM/CRAM to a coordinate-sorted, indexed BAM.

    Blocking -- call it through asyncio.to_thread.

    Sorting is conditional, because it is the expensive step. `samtools view -b`
    preserves record order, so an input whose header already says
    `@HD ... SO:coordinate` (the normal case for CRAM) only needs the format
    conversion. Anything else -- explicitly unsorted, queryname-sorted, or a header
    that does not say -- gets `samtools sort`.

    Sorting spills to disk: worst case it writes a full second copy of the data as
    `<prefix>.NNNN.bam`. `-T` puts those inside `work_dir`, the caller's scratch
    directory, which is removed in a finally block -- never on the shared /data
    volume, where a leaked intermediate would be exactly the class of bug this
    module was just fixed for.

    Returns:
        tuple: (bam size in bytes, index path, whether a sort was performed)
    """
    sort_order = read_sort_order(job_label, input_path, reference_path)
    needs_sort = sort_order != "coordinate"

    if needs_sort:
        logger.info(
            f"Job {job_label}: header sort order is {sort_order!r}; sorting "
            f"(-m {SORT_MEMORY} -@ {SORT_THREADS})"
        )
        argv = [
            "samtools", "sort",
            "-O", "bam",
            "-m", SORT_MEMORY,
            "-@", SORT_THREADS,
            "-T", os.path.join(work_dir, "samtools_sort"),
            "-o", output_bam,
        ]
        if reference_path:
            # `samtools sort` spells the reference --reference; -T is its temp prefix,
            # unlike `samtools view` where -T is the reference. Easy to get backwards.
            argv += ["--reference", reference_path]
        argv.append(input_path)
    else:
        logger.info(f"Job {job_label}: already coordinate-sorted; converting without a sort")
        # -@ as for the sort: without it the whole conversion, CRAM decoding and BGZF
        # compression both, ran on one core. 30x NA12878's 15 GB CRAM wrote its BAM
        # at 9 MiB/s with samtools at 99% CPU, over an hour for one file.
        argv = ["samtools", "view", "-b", "-@", SORT_THREADS]
        if reference_path:
            argv += ["-T", reference_path]
        argv += ["-o", output_bam, input_path]

    size = run_samtools_conversion(job_label, argv, output_bam)
    index_path = index_output_bam(job_label, output_bam)

    records = count_records(job_label, output_bam, index_path)
    if records == 0:
        _discard_output(index_path)
        _discard_output(output_bam)
        message = (
            f"The conversion produced a valid but empty BAM (0 alignment records) "
            f"from {os.path.basename(input_path)}. That is a truncated or wrong "
            f"input, not a negative result -- shipping it would read downstream as "
            f"'no variants found'."
        )
        logger.error(f"Job {job_label}: {message}")
        raise HTTPException(status_code=422, detail=message)

    logger.info(f"Job {job_label}: {records} alignment records")
    return size, index_path, needs_sort, records


async def _fail_step(job_client, message):
    """Report a step failure, best effort. A dead job server must not mask the error."""
    if not job_client:
        return
    try:
        await job_client.fail_step(message, {"error": message})
    except Exception as exc:
        logger.warning(f"Could not report step failure to job server: {exc}")


# ---------------------------------------------------------------------------
# GRCh37 -> GRCh38 liftover (/liftover-vcf)
#
# Real coordinate conversion via Picard's LiftoverVcf (bundled in GATK), not a
# chromosome rename. The repo's previous liftover module fed the UCSC chain file to
# `bcftools annotate --rename-chrs`, which only rewrites contig *names* and leaves
# every position untouched -- a GRCh37 file came out labelled GRCh38 with every
# coordinate still GRCh37, which is the worst possible outcome for a clinical
# pipeline. That module was deleted (commit 7b665cc) and this endpoint is its
# from-scratch replacement: LiftoverVcf maps each record through the chain intervals,
# re-checks the REF allele against the target FASTA, and writes anything it cannot
# carry over into a separate reject VCF with the reason in the FILTER column.
# ---------------------------------------------------------------------------


def _open_vcf_text(path):
    """Open a VCF for line reading, through gzip when it is (b)gzipped.

    Sniffs the magic bytes rather than trusting the extension: the paths handed to
    the helpers below are intermediate files this module itself named, but the very
    first one is the upload, and a `.vcf` upload that is secretly bgzipped (or the
    reverse) should be read correctly rather than parsed as binary noise. BGZF is
    valid gzip framing, so Python's gzip module reads bgzipped VCFs fine.
    """
    with open(path, 'rb') as probe:
        magic = probe.read(2)
    opener = gzip.open if magic == b'\x1f\x8b' else open
    return opener(path, 'rt', errors='ignore')


def vcf_contig_naming(job_label, path, sample_lines=200):
    """Return 'chr' or 'plain' for the contig naming a VCF actually uses.

    THE WHOLE LIFTOVER HINGES ON THIS. Picard LiftoverVcf matches each record's
    contig name against the chain's *source* contig names, and UCSC's
    hg19ToHg38.over.chain uses `chr1`-style names throughout. A b37/GRCh37 VCF
    very commonly names the same chromosome `1`. On a mismatch LiftoverVcf does
    not error -- it simply finds no chain for any record and rejects every single
    variant (`NoTarget`), which without the reject-rate guard below would come
    back as a "successful" near-empty VCF. So the naming is detected here and
    unprefixed input is renamed to `chr` form BEFORE LiftoverVcf ever sees it.

    Evidence order:
      1. `##contig=<ID=...>` header records -- the file's own declaration.
      2. The CHROM column of the first `sample_lines` data lines, for headers
         that carry no contig records (legal, and common in hand-made VCFs).

    Mixed naming in one file is refused rather than guessed about: half the
    records would lift and half would not, and no single rename map fixes a file
    that disagrees with itself.
    """
    header_names = []
    body_names = []
    try:
        with _open_vcf_text(path) as handle:
            body_seen = 0
            for line in handle:
                if line.startswith('##'):
                    if line.startswith('##contig=<'):
                        for field in line.strip()[len('##contig=<'):].rstrip('>').split(','):
                            key, sep, value = field.partition('=')
                            if sep and key.strip() == 'ID' and value.strip():
                                header_names.append(value.strip())
                    continue
                if line.startswith('#'):
                    continue
                name = line.split('\t', 1)[0].strip()
                if name:
                    body_names.append(name)
                    body_seen += 1
                    if body_seen >= sample_lines:
                        break
    except OSError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Could not read the VCF to determine its contig naming: {exc}",
        )

    names = header_names or body_names
    if not names:
        raise HTTPException(
            status_code=400,
            detail=(
                "The VCF carries no ##contig records and no data lines, so its "
                "contig naming cannot be determined and it cannot be lifted over."
            ),
        )

    prefixed = [n for n in names if n.lower().startswith('chr')]
    unprefixed = [n for n in names if not n.lower().startswith('chr')]
    if prefixed and unprefixed:
        raise HTTPException(
            status_code=400,
            detail=(
                "The VCF mixes chr-prefixed and unprefixed contig names "
                f"(e.g. {prefixed[0]!r} and {unprefixed[0]!r}). No single rename "
                "can make such a file match the liftover chain; normalise its "
                "contig naming and upload it again."
            ),
        )

    naming = 'chr' if prefixed else 'plain'
    logger.info(f"Job {job_label}: input VCF uses {naming!r} contig naming")
    return naming


# GRCh37/b37 -> UCSC hg19 contig spellings, for the pre-liftover rename. Only the
# primary assembly is mapped: the chain has no entries for GL* unplaced scaffolds
# anyway, so those keep their names and fall out of LiftoverVcf as individually
# rejected records (--WARN_ON_MISSING_CONTIG keeps that from being fatal). Both
# `MT` (b37) and bare `M` map to `chrM`, the UCSC spelling.
#
# MT/M stay in this table -- do not delete them -- but on real b37 input they
# never reach LiftoverVcf through it. Read on before "tidying" that.
#
# For every other entry here the rename is purely cosmetic: b37's `1` and
# hg19's `chr1` name the SAME sequence at the SAME coordinates, so
# rename-then-lift is correct. MT is the one contig where the spelling
# difference is also a sequence difference:
#
#   build          contig   sequence            length
#   GRCh38         chrM     NC_012920 (rCRS)     16569
#   GRCh37 / b37   MT       NC_012920 (rCRS)     16569   <- already the target
#   hg19           chrM     NC_001807 (Yoruba)   16571   <- genuinely different
#
# b37's MT is already rCRS -- already in GRCh38's coordinate system. The chain
# staged for this lift (UCSC's hg19ToHg38.over.chain.gz) is sourced from
# hg19's chrM, not b37's MT -- its own header says so:
#   chain 1560271 chrM 16571 + 0 16571 chrM 16569 + 0 16569
# so renaming a b37 MT record to chrM and pushing it through that chain
# applies hg19->rCRS's constant -2bp shift to a record that is already in rCRS
# coordinates. Inside MT-RNR1 that turns a real variant like m.1555A>G into
# 1553 -- silently wrong, on a build that never needed lifting to begin with.
#
# This was introduced in 93b2878 ("feat(liftover): real GRCh37/hg19 ->
# GRCh38 VCF liftover"), which added this rename map to fix a real failure:
# the UCSC chain is chr-prefixed and b37 VCFs are not, so without the rename
# LiftoverVcf rejected every record. MT was added by pattern-completion with
# its 26 neighbours. That commit's A/B check was sound and passed -- "7
# textbook PGx SNPs lift to their exact known GRCh38 positions, 0 rejected"
# -- but all seven are autosomal, so MT fell outside its scope, and nothing
# downstream reads chrM to catch the drift later. Found while designing the
# mtDNA integration (2026-08-30).
#
# So: on unprefixed (b37) input, run_liftover_pipeline calls
# split_mt_records() to hold MT/M out of the file handed to LiftoverVcf
# entirely, and glues them back into the lifted output afterwards renamed to
# chrM with coordinates UNTOUCHED -- a pure rename, never a pass through this
# chain. hg19's chrM is NOT touched by this: it is a genuinely different
# sequence from GRCh38's chrM and does need converting, and its MT-RNR1
# window lifts exactly (one ungapped 2796bp block), so the existing
# rename-then-lift path stays correct for a chr-prefixed (hg19) upload.
MT_IS_ALREADY_RCRS = frozenset({'MT', 'M'})

PLAIN_TO_CHR_CONTIGS = {
    **{str(i): f"chr{i}" for i in range(1, 23)},
    'X': 'chrX',
    'Y': 'chrY',
    'MT': 'chrM',
    'M': 'chrM',
}


def write_chr_rename_map(work_dir):
    """Write the bcftools --rename-chrs map (old-name TAB new-name per line)."""
    map_path = os.path.join(work_dir, 'plain_to_chr.txt')
    with open(map_path, 'w', encoding='utf-8') as handle:
        for old, new in PLAIN_TO_CHR_CONTIGS.items():
            handle.write(f"{old}\t{new}\n")
    return map_path


def rename_vcf_contigs_to_chr(job_label, input_path, output_path, work_dir):
    """Rename `1`-style contigs to `chr1` so the input matches the UCSC chain.

    `bcftools annotate --rename-chrs` here is doing the one thing it is actually
    good for -- renaming -- as a *preparation* for the real coordinate conversion,
    not instead of it. It rewrites both the ##contig header records and the CHROM
    column, streaming, no index required. Names absent from the map pass through
    unchanged. List argv, never shell=True: input_path derives from an uploaded
    filename.
    """
    map_path = write_chr_rename_map(work_dir)
    argv = [
        'bcftools', 'annotate',
        '--rename-chrs', map_path,
        '-O', 'z',
        '-o', output_path,
        input_path,
    ]
    logger.info(f"Job {job_label}: running {' '.join(argv)}")
    try:
        result = subprocess.run(argv, capture_output=True, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise HTTPException(
            status_code=500,
            detail=f"bcftools could not be executed - check container configuration ({exc})",
        )
    if result.returncode != 0:
        stderr = (result.stderr or b'').decode('utf-8', errors='replace').strip()
        raise HTTPException(
            status_code=500,
            detail=f"Contig renaming before liftover failed (bcftools annotate): {stderr}",
        )
    if not os.path.exists(output_path) or os.path.getsize(output_path) == 0:
        raise HTTPException(
            status_code=500,
            detail="bcftools annotate exited 0 but wrote no renamed VCF",
        )
    return output_path


def build_liftover_argv(input_path, lifted_path, chain_path, reject_path, reference_path):
    """Build the Picard LiftoverVcf command as an argv list.

    A list, never a shell string: input_path derives from an uploaded filename.
    Flag notes (GATK's Barclay wrapper around the Picard tool):
      -I / -O          input and output VCF; a `.vcf.gz` output is written as BGZF
                       by htsjdk, i.e. it comes out already bgzipped.
      -C               the chain file (--CHAIN); may be gzipped.
      --REJECT         where every unliftable record goes, reason in FILTER.
      -R               the *target* reference FASTA (--REFERENCE_SEQUENCE); its
                       .dict supplies the output header's contig records and its
                       sequence is what each lifted REF allele is checked against.
      --WARN_ON_MISSING_CONTIG true
                       records on contigs the chain does not know (b37 GL*
                       scaffolds, say) become individual rejects instead of
                       killing the whole run.
      --RECOVER_SWAPPED_REF_ALT true
                       the handful of sites where GRCh38 adopted the minor allele
                       as reference get their REF/ALT (and genotypes) swapped
                       instead of rejected as MismatchedRefAllele.
    """
    return [
        'gatk', 'LiftoverVcf',
        '-I', input_path,
        '-O', lifted_path,
        '-C', chain_path,
        '--REJECT', reject_path,
        '-R', reference_path,
        '--WARN_ON_MISSING_CONTIG', 'true',
        '--RECOVER_SWAPPED_REF_ALT', 'true',
    ]


def summarise_reject_reasons(path, top_n=5):
    """Tally the FILTER column of LiftoverVcf's reject VCF, most common first.

    LiftoverVcf writes *why* each record failed as the FILTER value (NoTarget,
    MismatchedRefAllele, IndelStraddlesMultipleIntervals, CannotLiftOver, ...).
    Surfacing the tally costs one pass and turns "812 variants were dropped" into
    something an operator can actually act on -- a wall of NoTarget means the
    chain never matched (naming/build), a spread of MismatchedRefAllele means the
    file was probably not GRCh37 to begin with.
    """
    if not os.path.exists(path):
        return {}
    reasons = {}
    with _open_vcf_text(path) as handle:
        for line in handle:
            if not line.strip() or line.startswith('#'):
                continue
            fields = line.split('\t')
            reason = fields[6].strip() if len(fields) > 6 else '.'
            reasons[reason] = reasons.get(reason, 0) + 1
    ranked = sorted(reasons.items(), key=lambda item: (-item[1], item[0]))
    return dict(ranked[:top_n])


def split_mt_records(job_label, input_path, work_dir):
    """Pull MT/M records out of a plain (b37) VCF before LiftoverVcf ever sees them.

    See MT_IS_ALREADY_RCRS's docstring above PLAIN_TO_CHR_CONTIGS for why: b37's MT
    is already rCRS -- already in the target's coordinate system -- so the correct
    "lift" for it is a pure rename, never a pass through a chain sourced from
    hg19's chrM.

    Called only from run_liftover_pipeline's unprefixed ('plain') branch. Returns
    `(rest_path, mt_path)`:
      rest_path  everything BUT MT/M. `input_path` itself, unchanged, when the
                 file carries no MT/M records at all -- the common case for a
                 targeted panel -- so nothing is filtered that was never there.
                 None when the file is MT/M-only: there is then nothing left to
                 hand to LiftoverVcf at all, which the caller must check for and
                 skip the conversion entirely (see run_liftover_pipeline) --
                 handing it a header-only VCF would make LiftoverVcf produce
                 zero records and trip the "implausible near-empty result"
                 guard on an input that needed no lifting in the first place.
      mt_path    the held-back MT/M records renamed to `chrM`, coordinates
                 untouched, ready to be spliced back into the lifted output by
                 merge_mt_passthrough(). None when there was nothing to hold back.
    """
    mt_raw = os.path.join(work_dir, 'mt_raw.vcf.gz')
    argv = ['bcftools', 'view', '-t', 'MT,M', '-Oz', '-o', mt_raw, input_path]
    logger.info(f"Job {job_label}: running {' '.join(argv)}")
    try:
        result = subprocess.run(argv, capture_output=True, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise HTTPException(
            status_code=500,
            detail=f"bcftools could not be executed - check container configuration ({exc})",
        )
    if result.returncode != 0:
        stderr = (result.stderr or b'').decode('utf-8', errors='replace').strip()
        raise HTTPException(
            status_code=500,
            detail=f"Extracting MT/M from the input before liftover failed (bcftools view): {stderr}",
        )

    if count_vcf_records(mt_raw) == 0:
        # No MT/M in this file -- nothing to hold back. A real bcftools always
        # writes a (header-only) output on success, so this is a genuine "zero
        # records" read, not a mistaken read of a file that was never written.
        _discard_output(mt_raw)
        return input_path, None

    # From here on MT/M records definitely exist, so mt_path is needed either
    # way -- whether or not anything else is left to lift. Rename MT/M -> chrM
    # now, once. This reuses the same rename map LiftoverVcf's other 26 entries
    # use -- correct here too, because for this file the map is doing nothing
    # but the rename its name promises: mt_raw contains only MT/M records, and
    # their coordinates are left exactly as they were. No chain is involved.
    mt_path = os.path.join(work_dir, 'mt_chrm.vcf.gz')
    rename_vcf_contigs_to_chr(job_label, mt_raw, mt_path, work_dir)

    rest_path = os.path.join(work_dir, 'non_mt.vcf.gz')
    argv = ['bcftools', 'view', '-t', '^MT,M', '-Oz', '-o', rest_path, input_path]
    logger.info(f"Job {job_label}: running {' '.join(argv)}")
    try:
        result = subprocess.run(argv, capture_output=True, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise HTTPException(
            status_code=500,
            detail=f"bcftools could not be executed - check container configuration ({exc})",
        )
    if result.returncode != 0:
        stderr = (result.stderr or b'').decode('utf-8', errors='replace').strip()
        raise HTTPException(
            status_code=500,
            detail=f"Removing MT/M from the input before liftover failed (bcftools view): {stderr}",
        )
    if not os.path.exists(rest_path) or os.path.getsize(rest_path) == 0:
        raise HTTPException(
            status_code=500,
            detail="bcftools view exited 0 but wrote no non-MT VCF",
        )

    if count_vcf_records(rest_path) == 0:
        # MT/M-only input: a header-only VCF is a nonzero-size file (the header
        # alone compresses to something), so the size check above does not catch
        # this -- it has to be a record count. There is nothing left to hand to
        # LiftoverVcf; the caller skips it entirely rather than running it on an
        # input guaranteed to come back with zero records.
        _discard_output(rest_path)
        return None, mt_path

    return rest_path, mt_path


def merge_mt_passthrough(job_label, lifted_path, mt_path, work_dir):
    """Splice held-back MT/M records into a lifted VCF, and re-sort.

    `lifted_path` was produced by LiftoverVcf from a file with MT/M already
    removed, so it carries none. `mt_path` (from split_mt_records) carries only
    chrM, at its original b37 coordinates. `bcftools concat` unions the two
    record sets under `lifted_path`'s header -- the one with the real GRCh38
    sequence dictionary -- and `bcftools sort` puts chrM back in the position
    that dictionary says it belongs, rather than trailing the file wherever
    concat happened to append it.
    """
    merged = os.path.join(work_dir, 'lifted_with_mt.vcf.gz')
    argv = ['bcftools', 'concat', '-Oz', '-o', merged, lifted_path, mt_path]
    logger.info(f"Job {job_label}: running {' '.join(argv)}")
    try:
        result = subprocess.run(argv, capture_output=True, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise HTTPException(
            status_code=500,
            detail=f"bcftools could not be executed - check container configuration ({exc})",
        )
    if result.returncode != 0:
        stderr = (result.stderr or b'').decode('utf-8', errors='replace').strip()
        raise HTTPException(
            status_code=500,
            detail=f"Merging MT back into the lifted output failed (bcftools concat): {stderr}",
        )
    if not os.path.exists(merged) or os.path.getsize(merged) == 0:
        raise HTTPException(
            status_code=500,
            detail="bcftools concat exited 0 but wrote no merged VCF",
        )

    sorted_path = os.path.join(work_dir, 'lifted_with_mt.sorted.vcf.gz')
    argv = ['bcftools', 'sort', '-T', work_dir, '-Oz', '-o', sorted_path, merged]
    logger.info(f"Job {job_label}: running {' '.join(argv)}")
    try:
        result = subprocess.run(argv, capture_output=True, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise HTTPException(
            status_code=500,
            detail=f"bcftools could not be executed - check container configuration ({exc})",
        )
    if result.returncode != 0:
        stderr = (result.stderr or b'').decode('utf-8', errors='replace').strip()
        raise HTTPException(
            status_code=500,
            detail=f"Sorting the MT-merged output failed (bcftools sort): {stderr}",
        )
    if not os.path.exists(sorted_path) or os.path.getsize(sorted_path) == 0:
        raise HTTPException(
            status_code=500,
            detail="bcftools sort exited 0 but wrote no sorted VCF",
        )

    # shutil.move, not os.replace: `sorted_path` is under work_dir (TEMP_DIR) and
    # `lifted_path` is on the shared /data volume -- typically a different
    # filesystem, where a bare rename raises EXDEV. shutil.move falls back to a
    # copy when a same-filesystem rename is not possible.
    shutil.move(sorted_path, lifted_path)


def run_liftover_pipeline(job_label, input_path, work_dir, lifted_path, reject_path,
                          chain_path, reference_path):
    """Normalise contig naming, run LiftoverVcf, index, and vouch for the result.

    Synchronous by design -- the endpoint runs it via asyncio.to_thread under
    _to_thread_semaphore, exactly like the CRAM/SAM conversions, so a long lift
    cannot stall the event loop (and with it /health).

    Every failure raises HTTPException, so a caller that returns normally can
    promise `lifted_path` exists, is BGZF, and passed the reject-rate guard.

    Returns:
        dict with n_lifted, n_rejected, reject_reasons, renamed_contigs, tbi path.
    """
    # Step 1: make the input's contig naming match the chain's (see
    # vcf_contig_naming's docstring for why every variant is silently rejected
    # otherwise). A chr-prefixed file is passed to LiftoverVcf untouched.
    naming = vcf_contig_naming(job_label, input_path)
    renamed_contigs = naming == 'plain'
    mt_path = None
    mt_only_input = False
    if renamed_contigs:
        # b37's MT is already rCRS -- already GRCh38's coordinate system -- so it
        # must never go through this hg19-sourced chain. See MT_IS_ALREADY_RCRS's
        # docstring above PLAIN_TO_CHR_CONTIGS. hg19's chrM (the 'chr' branch,
        # below) is a genuinely different sequence and is NOT touched by this --
        # it keeps going through LiftoverVcf like every other contig.
        rename_input, mt_path = split_mt_records(job_label, input_path, work_dir)
        if rename_input is None:
            # MT/M-only input (split_mt_records only returns None here once it
            # has confirmed mt_path is not). There is nothing left for
            # LiftoverVcf to do -- see the comment at the honesty gate below for
            # why this does not, and must not, run LiftoverVcf on a header-only
            # file just to prove that.
            mt_only_input = True
        else:
            chr_input = os.path.join(work_dir, 'chr_named_input.vcf.gz')
            rename_vcf_contigs_to_chr(job_label, rename_input, chr_input, work_dir)
            liftover_input = chr_input
    else:
        liftover_input = input_path

    if mt_only_input:
        # Every record in the input was MT/M, already rCRS, already renamed to
        # chrM with coordinates untouched by split_mt_records -- there is
        # nothing to convert, so LiftoverVcf never runs. shutil.move, not
        # os.replace: mt_path is under work_dir (TEMP_DIR) and lifted_path is on
        # the shared /data volume, typically a different filesystem, where a
        # bare rename raises EXDEV (see merge_mt_passthrough's docstring).
        shutil.move(mt_path, lifted_path)
    else:
        # Step 2: the actual coordinate conversion.
        argv = build_liftover_argv(
            liftover_input, lifted_path, chain_path, reject_path, reference_path
        )
        logger.info(f"Job {job_label}: running {' '.join(argv)}")
        try:
            result = subprocess.run(argv, capture_output=True, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise HTTPException(
                status_code=500,
                detail=f"GATK could not be executed - check container configuration ({exc})",
            )
        if result.returncode != 0:
            stderr = (result.stderr or b'').decode('utf-8', errors='replace').strip()
            # The tail is where Picard puts its actual complaint; the head is banner.
            raise HTTPException(
                status_code=500,
                detail=f"LiftoverVcf failed with exit code {result.returncode}: {stderr[-2000:]}",
            )

        if not os.path.exists(lifted_path) or os.path.getsize(lifted_path) == 0:
            raise HTTPException(
                status_code=500,
                detail=f"LiftoverVcf exited 0 but wrote no output to {lifted_path}",
            )
        with open(lifted_path, 'rb') as handle:
            if handle.read(2) != b'\x1f\x8b':
                raise HTTPException(
                    status_code=500,
                    detail=f"LiftoverVcf produced {lifted_path}, which is not a BGZF-framed VCF",
                )

        # Step 2b: splice the held-back MT/M records (untouched coordinates,
        # renamed to chrM) back into the lifted output, before the honesty gate
        # below counts it. That ordering matters: LIFTOVER_MAX_REJECT_FRACTION is
        # a fraction of *input* records, and MT/M were part of the input, so they
        # must be back in `n_lifted` before that fraction is computed, or
        # removing them from LiftoverVcf's view would silently shrink the
        # denominator instead of just rerouting records that were never going to
        # be rejected anyway.
        if mt_path:
            merge_mt_passthrough(job_label, lifted_path, mt_path, work_dir)

    # Step 3: the honesty gate. LiftoverVcf "succeeding" while rejecting nearly
    # everything is exactly what a chain/prefix mismatch looks like, and the cost
    # of letting it through is a clinical report computed from a fraction of the
    # patient's variants. See LIFTOVER_MAX_REJECT_FRACTION.
    #
    # This does not, and must not, fire for `mt_only_input`: LiftoverVcf never
    # ran, `reject_path` was therefore never written (count_vcf_records treats a
    # missing file as 0 -- see its docstring), and `n_lifted` is the MT/M
    # passthrough's own record count, which is > 0 by construction (split_mt_
    # records only reports an MT-only input once it has confirmed there is at
    # least one MT/M record to report). This guard exists to catch a
    # chain/prefix mismatch producing a near-empty *lifted* result -- it is not
    # "most of the input is missing", it is "every record present needed no
    # lifting", and those are not the same failure.
    n_lifted = count_vcf_records(lifted_path)
    n_rejected = count_vcf_records(reject_path)
    reject_reasons = summarise_reject_reasons(reject_path)
    total = n_lifted + n_rejected
    if total == 0:
        raise HTTPException(
            status_code=500,
            detail=(
                "LiftoverVcf produced no records at all - the input VCF appears to "
                "contain no variants, so there is nothing to lift over."
            ),
        )
    reject_fraction = n_rejected / total
    if reject_fraction > LIFTOVER_MAX_REJECT_FRACTION:
        raise HTTPException(
            status_code=500,
            detail=(
                f"Liftover rejected {n_rejected} of {total} variants "
                f"({reject_fraction:.0%}), which is implausible for a genuine "
                f"GRCh37 file (reject reasons: {reject_reasons}). This usually "
                "means the chain did not match the input - a wrong source build, "
                "or a contig-naming mismatch. Refusing to hand a near-empty VCF "
                "to the pipeline as if it were the patient's data."
            ),
        )

    # Step 4: tabix index. `bcftools index -t` writes the same .tbi `tabix -p vcf`
    # would (both are htslib); the standalone bgzip/tabix binaries are not in this
    # image, bcftools is. Best-effort on purpose: LiftoverVcf already sorted the
    # output against the target dictionary, and the pipeline re-indexes when no
    # .tbi travels with the VCF, so a failed index is a warning, not a lost run.
    tbi_path = f"{lifted_path}.tbi"
    try:
        index_result = subprocess.run(
            ['bcftools', 'index', '-t', '-f', lifted_path],
            capture_output=True,
            check=False,
        )
        if index_result.returncode != 0 or not os.path.exists(tbi_path):
            stderr = (index_result.stderr or b'').decode('utf-8', errors='replace').strip()
            logger.warning(f"Job {job_label}: could not tabix-index {lifted_path}: {stderr}")
            tbi_path = None
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning(f"Job {job_label}: could not tabix-index {lifted_path}: {exc}")
        tbi_path = None

    logger.info(
        f"Job {job_label}: lifted {n_lifted} records, rejected {n_rejected} "
        f"({reject_reasons or 'no rejects'})"
    )
    return {
        'n_lifted': n_lifted,
        'n_rejected': n_rejected,
        'reject_reasons': reject_reasons,
        'renamed_contigs': renamed_contigs,
        'vcf_index': tbi_path,
    }


@app.post("/liftover-vcf")
async def liftover_vcf(
    file: UploadFile = File(...),
    source_build: str = Form(...),
    reference_genome: str = Form("hg38"),
    patient_id: Optional[str] = Form(None),
    report_id: Optional[str] = Form(None),
    job_id: Optional[str] = Form(None),
    step_name: Optional[str] = Form("liftover")
):
    """
    Lift a GRCh37/hg19 VCF over to GRCh38 coordinates with Picard LiftoverVcf.

    Returns the lifted, bgzipped, tabix-indexed VCF's path on the shared /data
    volume, plus the reject VCF and honest statistics: how many records made it,
    how many were dropped and why. Variants that cannot be lifted (no chain
    interval, REF mismatch after lifting, indel straddling chain gaps) are NOT in
    the output -- callers surfacing this to a user must say the drop count out
    loud rather than presenting the lifted file as the complete original.

    A rejection rate above LIFTOVER_MAX_REJECT_FRACTION fails the request: that
    pattern means the chain never matched the input (wrong build or contig
    naming), and a near-empty "success" would produce wrong clinical results.
    """
    job_client = None
    work_dir = None
    output_dir = None
    try:
        # Initialize job client if Zaro Job PK is provided
        if job_id:
            try:
                job_client = JobClient(job_id=job_id, step_name=step_name)
                await job_client.start_step("Starting GRCh37->GRCh38 liftover")
            except Exception as e:
                logger.warning(f"Failed to initialize workflow client: {e}")
                job_client = None

        # source_build is caller-supplied: allowlist it before it selects anything.
        canonical_source = LIFTOVER_SOURCE_BUILDS.get((source_build or "").strip().lower())
        if not canonical_source:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Unsupported source_build {source_build!r} for liftover; "
                    f"supported: {sorted(LIFTOVER_SOURCE_BUILDS)}"
                ),
            )

        # The target must be GRCh38: it is the only build a chain exists for, and
        # the only build the rest of the pipeline accepts. Checked as a *build*
        # (hg38 and grch38 both pass) the same way the CRAM route reasons about
        # REFERENCE_BUILDS.
        target_key = (reference_genome or "hg38").strip().lower()
        if REFERENCE_BUILDS.get(target_key) != 'GRCh38':
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Liftover targets GRCh38 only; got reference_genome={reference_genome!r}. "
                    "Post hg38 (or grch38), or omit the field."
                ),
            )
        reference_path = REFERENCE_PATHS[target_key]
        if not os.path.exists(reference_path):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Liftover requires the GRCh38 reference FASTA, which is not present "
                    f"at {reference_path}. Fetch the reference before lifting."
                ),
            )

        chain_path = LIFTOVER_CHAIN_PATHS[(canonical_source, 'GRCh38')]
        if not os.path.exists(chain_path):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"The {canonical_source}->GRCh38 chain file is not present at "
                    f"{chain_path}. genome-downloader fetches UCSC's "
                    "hg19ToHg38.over.chain.gz there on a fresh deploy; its /status "
                    "says whether it did, and why not."
                ),
            )
        # The shared /reference can change after genome-downloader checked it.
        mismatch = await asyncio.to_thread(chain_mismatch, chain_path, LIFTOVER_CHAIN_SHA256)
        if mismatch:
            raise HTTPException(status_code=400, detail=mismatch)

        # Every prerequisite above is checked before any tool runs. LiftoverVcf refuses
        # a reference without its .dict (see ensure_sequence_dictionary).
        await asyncio.to_thread(ensure_sequence_dictionary, reference_path)

        # Sanitised for the same reason as every other route here: file.filename is
        # attacker-controlled and this name reaches subprocess argv and the shared
        # volume. See safe_upload_name's docstring.
        local_job_id = str(uuid.uuid4())
        work_dir = tempfile.mkdtemp(dir=TEMP_DIR)
        filename = safe_upload_name(file.filename or "input.vcf", local_job_id)
        input_path = os.path.join(work_dir, filename)
        # Outputs go on the shared volume, not this container's /tmp -- the caller
        # is a Nextflow process in another container and the ./data bind mount is
        # the only filesystem both can see. Same contract as conversion_output_dir's
        # docstring spells out for the BAM conversions.
        output_dir = conversion_output_dir(local_job_id, job_id, patient_id)
        # stored_stem(), not splitext: a `.vcf.gz` upload would otherwise become
        # `<name>.vcf.grch38.vcf.gz`.
        lifted_path = os.path.join(output_dir, f"{stored_stem(filename)}.grch38.vcf.gz")
        reject_path = os.path.join(output_dir, f"{stored_stem(filename)}.reject.vcf.gz")

        # Chunked for the same reason as the CRAM route: never buffer the upload.
        with open(input_path, "wb") as f:
            while chunk := await file.read(UPLOAD_CHUNK_BYTES):
                f.write(chunk)

        logger.info(f"Job {local_job_id}: Saved VCF for liftover to {input_path}")


        # to_thread under the semaphore, exactly like the CRAM/SAM conversions:
        # LiftoverVcf on a WGS VCF runs for minutes, and a blocking call here would
        # take /health (and the container healthcheck) down with it.
        async with _to_thread_semaphore:
            stats = await asyncio.to_thread(
                run_liftover_pipeline,
                local_job_id,
                input_path,
                work_dir,
                lifted_path,
                reject_path,
                chain_path,
                reference_path,
            )

        if job_client:
            await job_client.log_progress("Liftover completed", {
                "vcf_path": lifted_path,
                "reject_path": reject_path,
                "n_lifted": stats["n_lifted"],
                "n_rejected": stats["n_rejected"],
                "reject_reasons": stats["reject_reasons"],
            })
            # output_data, not just the message: the message is broadcast live and
            # filed in job_logs, but only output_data lands on the JobStep row, and
            # the report needs the counts after the run to state on which build --
            # and at what cost -- these results were produced.
            await job_client.complete_step(
                f"Lifted {stats['n_lifted']} variants to GRCh38 "
                f"({stats['n_rejected']} could not be lifted and were dropped)",
                output_data={
                    "n_lifted": stats["n_lifted"],
                    "n_rejected": stats["n_rejected"],
                    "reject_reasons": stats["reject_reasons"],
                    "source_build": canonical_source,
                    "target_build": "GRCh38",
                },
            )

        return {
            "success": True,
            "job_id": local_job_id,
            "vcf_path": lifted_path,
            "vcf": lifted_path,  # Alternative field name, matching the BAM routes
            "vcf_index": stats["vcf_index"],
            "reject_path": reject_path,
            "n_lifted": stats["n_lifted"],
            "n_rejected": stats["n_rejected"],
            "reject_reasons": stats["reject_reasons"],
            "renamed_contigs": stats["renamed_contigs"],
            "source_build": canonical_source,
            "target_build": "GRCh38",
            "message": (
                f"Lifted {filename} to GRCh38: {stats['n_lifted']} variants kept, "
                f"{stats['n_rejected']} dropped as unliftable"
            ),
        }

    except HTTPException as e:
        # Do not relabel a deliberate 4xx as a 500 on the way out.
        _cleanup_dir(output_dir)
        logger.error(f"Liftover failed: {e.detail}")
        await _fail_step(job_client, f"Liftover failed: {e.detail}")
        raise
    except Exception as e:
        _cleanup_dir(output_dir)
        logger.exception(f"Error in liftover: {e}")
        await _fail_step(job_client, f"Liftover failed: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Liftover failed: {str(e)}")
    finally:
        # The input copy (and any renamed intermediate) is never needed again.
        _cleanup_dir(work_dir)


# FASTQ alignment reference. A bind mount rather than part of this image: PyPGx
# forbids ALT contigs except chr22_KI270879v1_alt (GSTT1), so no published prebuilt
# index qualifies and it is built on the host by scripts/build-align-index.sh.
ALIGN_REFERENCE_FASTA = os.environ.get(
    "ALIGN_REFERENCE", os.path.join(REFERENCE_DIR, "pypgx", "pypgx_grch38.fasta")
)
# The two aligners read different indexes of that FASTA, built by the same script:
# bwa its own .amb/.ann/.bwt/.pac/.sa beside it, GATK's BwaSpark the .img, GATK's
# own format, which BwaMemIndexImageCreator writes and nothing else reads.
ALIGN_BWA_INDEX_SUFFIXES = (".amb", ".ann", ".bwt", ".pac", ".sa")
ALIGN_INDEX_IMAGE = os.environ.get("ALIGN_INDEX_IMAGE", f"{ALIGN_REFERENCE_FASTA}.img")

# ALIGN_ENGINE: "bwa" (the default) or "spark". Both are BWA-MEM; they differ in what
# they need. MEASURED 2026-12-15/19 on a 1.3x NA12878 pair (17.4 M pairs): bwa mem
# 0.7.19 at 4 threads finished in 72 min at 8.3 GB peak; BwaSpark, same input, was
# OOM-killed at 94% under 16 GB, and at local[8] under 28 GB it finished in 56 min
# having grown to the whole 28 GB. The 16 GB minimum host can only run bwa.
ALIGN_ENGINES = ("bwa", "spark")
ALIGN_DEFAULT_ENGINE = "bwa"


def align_engine():
    raw = os.environ.get("ALIGN_ENGINE", "").strip().lower()
    if not raw:
        return ALIGN_DEFAULT_ENGINE
    if raw in ALIGN_ENGINES:
        return raw
    logger.warning(
        f"ALIGN_ENGINE={raw!r} is not one of {', '.join(ALIGN_ENGINES)}; "
        f"using {ALIGN_DEFAULT_ENGINE}"
    )
    return ALIGN_DEFAULT_ENGINE


def missing_align_index(engine):
    """The index files `engine` needs that are not there, or [] when it can run."""
    if engine == "spark":
        needed = [ALIGN_INDEX_IMAGE]
    else:
        needed = [ALIGN_REFERENCE_FASTA + s for s in ALIGN_BWA_INDEX_SUFFIXES]
    return [path for path in needed if not os.path.exists(path)]


def _missing_index_refusal(engine, missing):
    what = (
        "GATK's bwa-mem index image (BwaSpark loads it and nothing else)"
        if engine == "spark"
        else "bwa's index"
    )
    return HTTPException(
        status_code=503,
        detail=(
            f"ALIGN_ENGINE={engine} needs {what}, and it is not built "
            f"({', '.join(missing)}). Build it with "
            + ("ALIGN_ENGINE=spark " if engine == "spark" else "")
            + "scripts/build-align-index.sh."
        ),
    )

# 20 GB of reads unless set. Comfortably above a targeted panel and a modest exome,
# below whole-genome sizes. What bounds it is disk and time, not a measured memory
# limit: alignment needs several times the reads' size in free disk (see
# FASTQ_ALIGN_DISK_FACTOR) and a whole genome takes many hours. Whether
# MarkDuplicatesSpark fits this container's memory limit at whole-genome scale has
# not been tested. ONE setting: app/api/utils/file_processor.py reads the same
# variable with the same default to make the same promise before the upload starts,
# compose.yml passes both the same value, and tests/test_fastq_lane_planning.py pins it.
FASTQ_MAX_UPLOAD_BYTES = int(
    os.environ.get("FASTQ_MAX_UPLOAD_BYTES", str(20 * 1024 ** 3))
)

# Free disk /align-fastq asks for before FastqToSam, as a multiple of the FASTQ's
# size on disk (both mates). Nothing the lane writes is deleted before the request
# ends (work_dir goes in its finally), so the peak is MarkDuplicatesSpark finishing,
# with all of this on disk at once, in multiples of the reads gzipped (GATK writes
# BAM at compression level 2):
#   work_dir       unaligned.bam (FastqToSam)                             ~1x
#   work_dir       aligned.bam (BwaSpark; alignment tags, unsorted)       ~1.5x
#   work_dir       Spark's shuffle for the coordinate sort (--tmp-dir;
#                  raw BAM records, LZF-compressed)                       ~3x
#   /data/results  aligned_<id>.bam.parts/ and the BAM merged from them
#                  (MarkDuplicatesSpark; both exist while it merges)      ~1.5x each
# About 8.5x, rounded up. The input itself is linked from /data, or already on disk
# when this is checked. Measured 2026-10-16 on 2% of NA12878's 30x reads (1.08 GB
# gzipped, 7.6 M pairs; disk sampled every 5 s): the peak came as MarkDuplicatesSpark
# finished, 5.5 GB in work_dir and 1.1 GB of output, about 6.1x, so 9 leaves room for
# the samples it missed and for larger inputs, not yet measured at exome or genome
# scale. An uncompressed FASTQ is several times its gzipped size, so it is asked for
# more than it needs.
FASTQ_ALIGN_DISK_FACTOR = 9
# A plain FASTQ is several times its gzipped size (NA12878's binned qualities about
# 5x; older, finer qualities compress less), and the factor above is per gzipped
# byte. 3 errs toward asking too much, not too little.
FASTQ_PLAIN_TO_GZIP = 3

# Below this share of reads aligned, /align-fastq refuses. Human short-read data aligns
# at well over 90% (this stack's panel runs: over 99%); half leaves room for a
# contaminated saliva sample while catching another species or the wrong library.
ALIGN_MIN_MAPPED_FRACTION = 0.5


def _gatk_error_summary(output, limit=600):
    """The useful part of a failed GATK run, which is never the end of it.

    A Spark failure ends in a hundred lines of RDD frames, so taking the tail --
    the obvious thing, and what this did first -- reports
    "MapPartitionsRDD.compute(MapPartitionsRDD.scala:52)" and hides the one line
    that says what went wrong. The exception messages are near the TOP. Picks the
    first line naming a cause, falling back to the tail only when nothing matches.
    """
    markers = ("A USER ERROR", "Caused by:", "GATKException", "Exception:", "ERROR ")
    for line in output.splitlines():
        stripped = line.strip()
        if any(marker in stripped for marker in markers):
            return stripped[:limit]
    return output.strip()[-limit:]


def _link_shared(shared_input, dest):
    """Read an input already on the shared /data volume in place, linked at `dest`
    (app/utils/shared_input.py); a path it may not read is the caller's mistake."""
    try:
        return link_shared_input(shared_input, dest)
    except SharedInputRefused as exc:
        raise HTTPException(status_code=400, detail=str(exc))


def _one_input(file, shared_input):
    """The display name of the one input sent: an upload, or a shared path."""
    if (file is None) == (shared_input is None):
        raise HTTPException(
            status_code=400,
            detail="Send the input as file, or its shared path as shared_input -- one of them.",
        )
    return file.filename if file is not None else os.path.basename(shared_input)


def _fastq_over_budget():
    return HTTPException(
        status_code=413,
        detail=(
            f"FASTQ upload exceeds the "
            f"{FASTQ_MAX_UPLOAD_BYTES / 1024 ** 3:g} GB limit (both mates "
            "count together). Align whole-genome reads yourself "
            "(nf-core/sarek, or bwa-mem against GRCh38) and upload the BAM "
            "or CRAM."
        ),
    )


def _alignment_disk_refusal(fastq_paths, work_dir, output_dir):
    """A 507 if the disk cannot hold what aligning `fastq_paths` writes, else None.

    Most of it lands in work_dir, on this container's writable layer (TMPDIR), and
    the last BAM on /data. From in here there is no telling whether the two share a
    disk underneath -- on a default install they do -- so each must have room for
    the whole of it. A snapshot: another job writing at the same time can still use
    the space up.
    """
    size = sum(os.path.getsize(path) for path in fastq_paths)
    gzipped = sum(
        os.path.getsize(path) / (1 if _looks_gzipped(path) else FASTQ_PLAIN_TO_GZIP)
        for path in fastq_paths
    )
    needed = gzipped * FASTQ_ALIGN_DISK_FACTOR
    free = min(shutil.disk_usage(work_dir).free, shutil.disk_usage(output_dir).free)
    if free >= needed:
        return None
    gb = 1024 ** 3
    return HTTPException(
        status_code=507,
        detail=(
            f"Aligning these {size / gb:.1f} GB of reads needs about {needed / gb:.1f} "
            f"GB of free disk for its intermediate files; {free / gb:.1f} GB is free. "
            "Free some space, or align the reads yourself (nf-core/sarek, or bwa-mem "
            "against GRCh38) and upload the BAM or CRAM."
        ),
    )


async def _stream_capped_fastq(file, dest, budget):
    """Write one FASTQ upload to `dest`, drawing down the shared byte budget.

    `budget` is a one-element list so both mates of a pair spend a single allowance;
    checking each against the cap separately would let 12 GB + 12 GB through.

    This does NOT keep an oversized body off disk: Starlette has already spooled every
    file part to a temporary file before the handler runs (its ``max_part_size`` bounds
    non-file fields only). What it stops is the copy into the work directory and the
    alignment. The gate that refuses before any bytes move is the app's, at upload;
    the only client of this endpoint is main.nf, posting a file the app accepted.
    """
    with open(dest, "wb") as handle:
        while chunk := await file.read(UPLOAD_CHUNK_BYTES):
            budget[0] -= len(chunk)
            if budget[0] < 0:
                handle.close()
                _discard_output(dest)
                raise _fastq_over_budget()
            handle.write(chunk)


def _warm_index_image(job_label, path, chunk_bytes=16 * 1024 * 1024):
    """Read the bwa-mem index image once, sequentially, before BwaSpark maps it.

    BwaSpark memory-maps the 5.4 GB image and then touches it at random. When the
    image sits on a Windows-backed mount -- WSL's 9P/DrvFs, which is where
    ZAROPGX_ALIGN_REFERENCE puts it to keep large files off C: -- every page fault on a
    cold cache is a 9P round trip, and the aligner effectively stops. Measured
    2026-09-26 after a reboot: the Spark executor sat in p9_client_rpc for 8+ minutes
    having read 110 MB of input. A sequential read fills the page cache at 9P's
    streaming rate -- 150 s cold (36 MB/s), 25 s warm (220 MB/s) -- and the same stuck
    process resumed at a full core the moment it finished.

    On a native Linux filesystem this is a few seconds and changes nothing, so it is
    unconditional rather than a guess about which disk the image is on. Returns the
    bytes read, which is what the test checks: a partial read leaves the remainder to
    fault in over 9P, which is the stall itself.
    """
    started = time.monotonic()
    total = 0
    with open(path, "rb", buffering=0) as handle:
        while block := handle.read(chunk_bytes):
            total += len(block)
    logger.info(
        f"Job {job_label}: warmed {os.path.basename(path)} "
        f"({total / 1024 ** 3:.1f} GB) in {time.monotonic() - started:.0f}s"
    )
    return total


# The Spark steps (BwaSpark, MarkDuplicatesSpark) run in local mode, and left to
# themselves take local[*] -- every thread the container can see, which is every host
# thread -- and a JVM sized at a quarter of the container's memory. bwa's native buffers
# grow with the threads, on top of the 5.4 GB index image it maps. MEASURED 2026-12-15:
# a FASTQ run on a 20-thread host reached ~29 GB resident under a 28 GB cap and froze
# the desktop beside it. So the threads are capped, and the heap can be set.
#
# ALIGN_SPARK_THREADS: Spark's local[N]. Unset, the CPUs this container may use (its
# cgroup quota, else its affinity), at most 8.
# ALIGN_SPARK_HEAP: the JVM's -Xmx, e.g. "8g". Unset, Java's own default.
SPARK_DEFAULT_MAX_THREADS = 8


def available_cpus():
    """The CPUs this process may use: the cgroup v2 quota (`docker run --cpus`) when one
    is set, else the CPUs it is allowed to run on."""
    try:
        allowed = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        allowed = os.cpu_count() or 1
    try:
        with open("/sys/fs/cgroup/cpu.max", encoding="utf-8") as handle:
            quota, period = handle.read().split()[:2]
        if quota != "max":
            allowed = min(allowed, max(1, -(-int(quota) // int(period))))
    except (OSError, ValueError):
        pass
    return max(1, allowed)


def spark_threads():
    raw = os.environ.get("ALIGN_SPARK_THREADS", "").strip()
    if raw:
        try:
            value = int(raw)
            if value >= 1:
                return value
        except ValueError:
            pass
        logger.warning(f"ALIGN_SPARK_THREADS={raw!r} is not a positive integer; ignored")
    return min(SPARK_DEFAULT_MAX_THREADS, available_cpus())


def spark_heap():
    raw = os.environ.get("ALIGN_SPARK_HEAP", "").strip()
    if not raw:
        return None
    if re.fullmatch(r"[1-9][0-9]*[mMgG]", raw):
        return raw.lower()
    logger.warning(f"ALIGN_SPARK_HEAP={raw!r} is not a heap size like 8g; ignored")
    return None


def spark_argv(tool, args):
    """`gatk <tool> <args>` for a Spark tool, with the thread cap and, when set, the
    heap (spark_threads, spark_heap)."""
    heap = spark_heap()
    return [
        "gatk",
        *(["--java-options", f"-Xmx{heap}"] if heap else []),
        tool,
        *args,
        "--spark-master",
        f"local[{spark_threads()}]",
    ]


def _run_align_step(job_label, argv, label):
    """Run one GATK alignment step, failing loudly on a non-zero exit.

    Separate from the conversion runners because those vouch for samtools output;
    this only has to turn a Java stack trace into an HTTPException whose detail names
    the step, so a Nextflow failure points at FastqToSam or the bwa pipeline rather
    than at a bare exit status.
    """
    logger.info(f"Job {job_label}: {label}: {' '.join(str(a) for a in argv)}")
    result = subprocess.run(argv, capture_output=True, text=True)
    if result.returncode != 0:
        output = result.stderr or result.stdout or ""
        logger.error(f"Job {job_label}: {label} failed:\n{output[-8000:]}")
        raise HTTPException(
            status_code=500, detail=f"{label} failed: {_gatk_error_summary(output)}"
        )


# bwa mem's threads: the CPUs this container may use, at most 8, as for Spark. Its
# memory hardly moves with them (the 5.4 GB index plus a batch of reads per thread).
BWA_MAX_THREADS = 8
# Bases bwa mem takes per batch, fixed so its output does not depend on the threads.
# 10 M, not the 100 M GATK's pipelines pass: bwa holds a batch's alignments in memory,
# and MEASURED 2026-12-19 on the 1.3x NA12878 pair, 4 threads under 16 GB, its process
# memory peaked at 12.9 GB with 100 M and 5.9 GB with 10 M, in the same 63 minutes.
BWA_BATCH_BASES = "10000000"
# samtools sort's memory per thread before it spills to work_dir.
SORT_MEMORY_PER_THREAD = "512M"


def bwa_threads():
    return min(BWA_MAX_THREADS, available_cpus())


def bwa_version():
    """bwa's own version line ("0.7.19-r1273"), or "" when it cannot be read."""
    try:
        result = subprocess.run(["bwa"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return ""
    match = re.search(r"^Version:\s*(\S+)", result.stderr or "", re.MULTILINE)
    return match.group(1) if match else ""


def bwa_mem_pipeline(reads_argv, out_bam, work_dir, *, read_group=None, header=None,
                     interleaved=False, comments=False):
    """bwa mem with mate fixing, then coordinate sort and duplicate marking: two pipes,
    run one after the other (_run_pipes).

    ``reads_argv``: bwa's read arguments -- one FASTQ, two mates, or "-" when a stage
    before feeds it. ``read_group``: bwa's -R line. ``header``: a file of header lines
    for -H (the uploaded @RG lines). ``comments``: -C, copying each read's FASTQ
    comment (its RG tag, from samtools fastq -T RG) into its record.

    Duplicates are marked with samtools markdup, after fixmate -m adds the mate scores
    it chooses between pairs with. Not cosmetic, for the reason /align-fastq gives.

    Two pipes, not one, for memory. MEASURED 2026-12-19, 1.3x NA12878 pair, 4 threads
    under 16 GB, at bwa's then 100 M batch: as one pipe, bwa and samtools sort,
    filling its buffers beside it, held 15.2 GB of process memory at once. bwa's output goes
    to work_dir first, at fast compression, and sort starts once bwa has exited, so
    the peak is the larger of the two rather than their sum.
    """
    threads = str(bwa_threads())
    bwa = [
        "bwa", "mem", "-t", threads, "-K", BWA_BATCH_BASES,
        # Supplementary alignments soft-clipped, not hard-clipped: every record of a
        # read keeps its whole sequence.
        "-Y",
        *(["-p"] if interleaved else []),
        *(["-C"] if comments else []),
        *(["-R", read_group] if read_group else []),
        *(["-H", header] if header else []),
        ALIGN_REFERENCE_FASTA,
        *reads_argv,
    ]
    aligned = os.path.join(work_dir, "aligned.fixmate.bam")
    return [
        [bwa, ["samtools", "fixmate", "-m", "-O", "bam,level=1", "-", aligned]],
        [
            [
                "samtools", "sort", "-u", "-@", threads, "-m", SORT_MEMORY_PER_THREAD,
                "-T", os.path.join(work_dir, "sort"), aligned,
            ],
            ["samtools", "markdup", "-@", threads, "-", out_bam],
        ],
    ]


def _run_pipes(job_label, pipes, label):
    """Each of ``pipes`` in turn (_run_pipe); a file one writes for the next is
    removed once the next has read it."""
    for i, stages in enumerate(pipes):
        _run_pipe(job_label, stages, label)
        if i:
            previous = pipes[i - 1][-1][-1]
            if os.path.isfile(previous):
                os.remove(previous)


def _run_pipe(job_label, stages, label):
    """Run ``stages`` as one shell-free pipe, failing loudly if any stage fails.

    Every stage's stderr goes to its own file, so a failure names the stage that
    failed and says what it said, rather than the last stage's "truncated file".
    """
    logger.info(
        f"Job {job_label}: {label}: "
        + " | ".join(" ".join(str(a) for a in argv) for argv in stages)
    )
    errors = [tempfile.TemporaryFile(mode="w+") for _ in stages]
    procs = []
    try:
        previous = None
        for i, argv in enumerate(stages):
            last = i == len(stages) - 1
            proc = subprocess.Popen(
                argv,
                stdin=previous.stdout if previous else subprocess.DEVNULL,
                stdout=None if last else subprocess.PIPE,
                stderr=errors[i],
            )
            if previous:
                # Only the next stage holds the pipe, so a stage that dies is seen as
                # a broken pipe upstream rather than hanging it.
                previous.stdout.close()
            procs.append(proc)
            previous = proc
        codes = [proc.wait() for proc in procs]
        failed = [i for i, code in enumerate(codes) if code != 0]
        if failed:
            # The first stage to fail is the cause; the ones after it starved.
            i = failed[0]
            errors[i].seek(0)
            output = errors[i].read()
            name = " ".join(stages[i][:2])
            logger.error(f"Job {job_label}: {label} failed in {name}:\n{output[-8000:]}")
            raise HTTPException(
                status_code=500,
                detail=f"{label} failed in {name}: {_gatk_error_summary(output)}",
            )
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        for handle in errors:
            handle.close()


@app.post("/align-fastq")
async def align_fastq(
    file: Optional[UploadFile] = File(None),
    # The second mate of a paired-end run. Absent means single-end.
    file2: Optional[UploadFile] = File(None),
    # Or the paths of files already on the shared /data volume, read in place.
    shared_input: Optional[str] = Form(None),
    shared_input2: Optional[str] = Form(None),
    reference_genome: str = Form("hg38"),
    patient_id: Optional[str] = Form(None),
    report_id: Optional[str] = Form(None),
    job_id: Optional[str] = Form(None),
    step_name: Optional[str] = Form("gatk_alignment")
):
    """
    Align single- or paired-end FASTQ to GRCh38; return a sorted, duplicate-marked BAM.

    This route used to answer 501 on the stated grounds that "this service ships no
    aligner". That was never true. GATK bundles bwa-mem as a JNI native --
    `libbwa.Linux.so` sits inside gatk-package-4.7.0.0-local.jar, and
    `BwaMemIndexImageCreator` runs bwa's own BWT construction -- so an aligner has
    been in this image for as long as GATK 4 has. What was missing was the endpoint,
    not the tool, and "no aligner ships" sent people away to do something this stack
    could already do.

    ALIGN_ENGINE picks how; both are BWA-MEM, and both mark duplicates.

      bwa (default)  bwa mem | samtools fixmate -m | samtools sort | samtools markdup,
                     two pipes (bwa_mem_pipeline), against bwa's own index. Fits the
                     16 GB minimum host (see ALIGN_ENGINE's comment for the measurements).
      spark          GATK's FastqToSam (FASTQ -> unaligned BAM with the read group;
                     the Bwa*Spark tools take no FASTQ), BwaSpark against GATK's index
                     image, MarkDuplicatesSpark. Its memory grows to the container's.

    Duplicate marking is not cosmetic: bcftools mpileup, which PyPGx's create-input-vcf
    runs, skips duplicate-flagged reads, so unmarked PCR duplicates would count as
    independent evidence and can tip a genotype. (PyPGx gets --variants only here, so
    no copy number is called from this BAM.)

    On the Spark path, the single combined tool that aligns and marks,
    BwaAndMarkDuplicatesPipelineSpark, is deliberately NOT used: it ignores --single-end-alignment and dies with "We're
    supposed to be aligning paired reads, but there are an odd number of them". Run as
    two steps, both work.

    The reference is a bind mount, not part of this image. PyPGx requires alignment to
    main contigs only, with the single exception of chr22_KI270879v1_alt (GSTT1), and
    no published prebuilt index satisfies both halves -- so it is built on the host by
    scripts/build-align-index.sh, which also writes the index the engine reads.

    PL: is detected from the reads rather than assumed or asked (fastq_platform.py). A
    FASTQ whose platform cannot be established is refused: PL: reaches GATK and PyPGx,
    and guessing it writes an unverified claim about the sample into everything
    downstream.

    SM: is the job id, so the VCF sample column stays machine-generated exactly as the
    BAM and VCF lanes already produce it.

    Single-end or paired-end. A second mate arrives as `file2`; the two draw down ONE
    shared byte budget (a 12 GB + 12 GB pair is 24 GB of reads however it is split),
    must come from the same platform, and are handed to bwa mem as two files (FastqToSam
    as -F1/-F2 on the Spark path); either checks that the read names pair up.
    """
    job_client = None
    work_dir = None
    output_dir = None
    try:
        name = _one_input(file, shared_input)
        if file2 is not None and shared_input2 is not None:
            raise HTTPException(
                status_code=400,
                detail="Send the second mate as file2, or its shared path as shared_input2 -- one of them.",
            )
        # Opened BEFORE the validation below, deliberately. A caller that reaches this
        # route is mid-run, and the refusals here are the ones most likely to fire on a
        # deployment that never staged the reference -- so they have to reach the job
        # log, or the operator sees a bare "exit status (1)" from Nextflow pointing
        # nowhere near the cause. Same argument the old 501 made for itself.
        if job_id:
            try:
                job_client = JobClient(job_id=job_id, step_name=step_name)
                await job_client.start_step("Aligning the reads to GRCh38")
            except Exception as e:
                logger.warning(f"Failed to initialize workflow client: {e}")
                job_client = None

        target_key = (reference_genome or "hg38").strip().lower()
        if REFERENCE_BUILDS.get(target_key) != 'GRCh38':
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Alignment targets GRCh38 only; got reference_genome="
                    f"{reference_genome!r}. Everything downstream is GRCh38-only."
                ),
            )
        if not os.path.exists(ALIGN_REFERENCE_FASTA):
            raise HTTPException(
                status_code=503,
                detail=(
                    f"The alignment reference is not present at {ALIGN_REFERENCE_FASTA}. "
                    "It is a host-side bind mount rather than part of this image, and "
                    "must be built before this lane can run: scripts/build-align-index.sh."
                ),
            )
        engine = align_engine()
        missing = missing_align_index(engine)
        if missing:
            raise _missing_index_refusal(engine, missing)

        local_job_id = str(uuid.uuid4())
        work_dir = tempfile.mkdtemp(dir=TEMP_DIR)
        filename = safe_upload_name(name or "reads.fastq", local_job_id)
        input_path = os.path.join(work_dir, filename)
        # A distinct prefix, because safe_upload_name keeps only the extension of the
        # caller's name: two mates called reads_1.fq.gz / reads_2.fq.gz would otherwise
        # sanitise to the same path and the second would overwrite the first.
        mate_path = None
        mate_name = (
            file2.filename if file2 is not None
            else os.path.basename(shared_input2) if shared_input2 is not None
            else None
        )
        if mate_name is not None:
            mate_path = os.path.join(
                work_dir,
                "mate2_" + safe_upload_name(mate_name or "reads.fastq", local_job_id),
            )

        # One budget across both mates. An upload is capped while streaming, not by
        # trusting a client-supplied Content-Length, and the partial file is discarded
        # on breach; a mate already on disk spends its size. Each mate may arrive
        # either way: bin/input-args decides per file.
        budget = [FASTQ_MAX_UPLOAD_BYTES]
        for upload, shared, dest in (
            (file, shared_input, input_path),
            (file2, shared_input2, mate_path),
        ):
            if shared is not None:
                _link_shared(shared, dest)
                budget[0] -= os.path.getsize(dest)
                if budget[0] < 0:
                    raise _fastq_over_budget()
            elif upload is not None:
                await _stream_capped_fastq(upload, dest, budget)

        call = detect_fastq_platform(input_path)
        if not call.determined:
            raise HTTPException(
                status_code=422,
                detail=(
                    "The sequencing platform of this FASTQ could not be determined: "
                    f"{call.reason}. Upload the original run files, or align the reads "
                    "yourself and upload the BAM, CRAM or SAM."
                ),
            )
        # The same admission rule the app's planner applies, repeated here because a
        # hand-run `nextflow run --input_type fastq` reaches this route without ever
        # passing through it. BwaSpark has no long-read preset and OptiType is
        # short-read only, so a long-read FASTQ aligned here would produce confident
        # output from tools that cannot read it.
        if call.platform not in SHORT_READ_PLATFORMS:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"This FASTQ is from a long-read platform ({call.platform}). Only "
                    "short reads are aligned here. Align long reads with minimap2 "
                    "against GRCh38 and upload the BAM or CRAM."
                ),
            )
        if mate_path:
            # Two files that disagree about their instrument are not a mate pair, and
            # PL: can only carry one answer. Checked before any GATK work is spent;
            # FastqToSam then checks the read names themselves.
            mate_call = detect_fastq_platform(mate_path)
            if mate_call.platform != call.platform:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        "The two FASTQs do not come from the same sequencing run "
                        f"({call.platform or 'undetermined'}, "
                        f"{mate_call.platform or 'undetermined'}). Upload the matching "
                        "R1 and R2, or each file as its own analysis."
                    ),
                )
        logger.info(
            f"Job {local_job_id}: platform {call.platform} ({call.evidence}), "
            f"{'paired' if mate_path else 'single'}-end"
        )

        output_dir = conversion_output_dir(local_job_id, job_id, patient_id)
        # Before any GATK work, so a FASTQ the disk cannot hold is refused in seconds
        # rather than filling the disk an hour in. A full host disk takes more than
        # this job with it: on 2026-10-13 it crashed the desktop session.
        refusal = _alignment_disk_refusal(
            [p for p in (input_path, mate_path) if p], work_dir, output_dir
        )
        if refusal is not None:
            raise refusal
        output_bam = os.path.join(output_dir, f"aligned_{local_job_id}.bam")

        if engine == "bwa":
            if job_client:
                await job_client.log_progress(
                    f"Aligning with bwa mem ({call.platform})",
                    {"platform": call.platform},
                )
            # bwa mem reads the FASTQs as they are, gzipped or not; the read group
            # FastqToSam writes on the Spark path goes in as -R, with the same fields.
            # Every value in it is generated here or detected, never the caller's.
            read_group = "\\t".join([
                "@RG",
                f"ID:{local_job_id}",
                f"SM:{job_id or local_job_id}",
                f"PL:{call.platform}",
                f"LB:{report_id or local_job_id}",
                f"PU:{local_job_id}",
            ])
            async with _to_thread_semaphore:
                await asyncio.to_thread(
                    _run_pipes,
                    local_job_id,
                    bwa_mem_pipeline(
                        [p for p in (input_path, mate_path) if p],
                        output_bam,
                        work_dir,
                        read_group=read_group,
                    ),
                    "bwa mem",
                )
        else:
            unaligned = os.path.join(work_dir, "unaligned.bam")

            if job_client:
                await job_client.log_progress(
                    f"Preparing reads ({call.platform})", {"platform": call.platform}
                )

            # to_thread under the semaphore, the same shape the liftover and CRAM/SAM
            # conversions use: these are multi-minute Java processes, and a blocking call
            # here would take /health (and the container healthcheck) down with it.
            async with _to_thread_semaphore:
                await asyncio.to_thread(
                    _run_align_step,
                    local_job_id,
                    [
                        "gatk", "FastqToSam",
                        "-F1", input_path,
                        *(["-F2", mate_path] if mate_path else []),
                        "-O", unaligned,
                        "-SM", job_id or local_job_id,
                        "-RG", local_job_id,
                        "-PL", call.platform,
                        "-LB", report_id or local_job_id,
                        "-PU", local_job_id,
                        "--TMP_DIR", work_dir,
                    ],
                    "FastqToSam",
                )

            if job_client:
                await job_client.log_progress("Loading the alignment index")

            # Before BwaSpark maps the index, not after -- see _warm_index_image. Under the
            # semaphore because it is a multi-GB read, the same reason the GATK steps are.
            async with _to_thread_semaphore:
                await asyncio.to_thread(_warm_index_image, local_job_id, ALIGN_INDEX_IMAGE)

            if job_client:
                await job_client.log_progress("Aligning with bwa-mem")

            # BwaSpark then MarkDuplicatesSpark, NOT BwaAndMarkDuplicatesPipelineSpark.
            # The combined tool would be the obvious choice and it does not work here: it
            # ignores --single-end-alignment and dies with "We're supposed to be aligning
            # paired reads, but there are an odd number of them" on a single-end input,
            # measured against a real 96,781-read FASTQ. It is a BETA tool and this is the
            # kind of gap that earns the label. Run separately, both halves are fine --
            # BwaSpark honours the flag, and MarkDuplicatesSpark marks single-end
            # duplicates by 5' position as it should (1,185 of 97,023 on the same data).
            aligned = os.path.join(work_dir, "aligned.bam")
            async with _to_thread_semaphore:
                await asyncio.to_thread(
                    _run_align_step,
                    local_job_id,
                    spark_argv("BwaSpark", [
                        "-I", unaligned,
                        "-O", aligned,
                        "-R", ALIGN_REFERENCE_FASTA,
                        "--bwa-mem-index-image", ALIGN_INDEX_IMAGE,
                        "--single-end-alignment", "false" if mate_path else "true",
                        "--tmp-dir", work_dir,
                    ]),
                    "BwaSpark",
                )

            if job_client:
                await job_client.log_progress("Marking duplicates")

            # Not cosmetic: bcftools mpileup skips duplicate-flagged reads, so without
            # this PCR duplicates would count as independent evidence for a genotype.
            async with _to_thread_semaphore:
                await asyncio.to_thread(
                    _run_align_step,
                    local_job_id,
                    spark_argv("MarkDuplicatesSpark", [
                        "-I", aligned,
                        "-O", output_bam,
                        "--tmp-dir", work_dir,
                    ]),
                    "MarkDuplicatesSpark",
                )

        index_path = index_output_bam(local_job_id, output_bam)
        # Mapped reads, not records. Every read of a FASTQ comes out of BwaSpark as a
        # record, mapped or not, so counting records could never catch the input this
        # guard exists for: a non-human sample, the wrong library, or adapter-only reads
        # align at (near) zero and would go on to read as "nothing found" -- or, where
        # PharmCAT assumes absent positions are reference, as normal results.
        mapped, unmapped = count_mapped_and_unmapped(
            local_job_id, output_bam, index_path
        )
        total = mapped + unmapped
        if total == 0 or mapped < total * ALIGN_MIN_MAPPED_FRACTION:
            _discard_output(index_path)
            _discard_output(output_bam)
            share = f"{mapped / total:.1%}" if total else "0%"
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Only {mapped} of {total} reads ({share}) aligned to GRCh38. "
                    "These are not usable human reads (another species, the wrong "
                    "library, or mostly adapter)."
                ),
            )

        aligner = f"bwa mem {bwa_version()}".strip() if engine == "bwa" else "GATK BwaSpark"
        if job_client:
            # The step's record: the report credits the aligner that ran from it.
            await job_client.complete_step(
                "Alignment complete",
                {
                    "aligner": aligner,
                    "platform": call.platform,
                    "paired": bool(mate_path),
                    "records": total,
                    "mapped_reads": mapped,
                },
            )

        return {
            "success": True,
            "job_id": local_job_id,
            "bam_path": output_bam,
            "bam": output_bam,
            "bam_index": index_path,
            "bam_size_bytes": os.path.getsize(output_bam),
            "records": total,
            "mapped_reads": mapped,
            "platform": call.platform,
            "platform_evidence": call.evidence,
            "duplicates_marked": True,
            "aligner": aligner,
            "paired": bool(mate_path),
            "message": (
                f"Aligned {filename} to GRCh38 ({mapped} of {total} reads mapped, "
                "duplicates marked)"
            ),
        }

    except HTTPException as e:
        _cleanup_dir(output_dir)
        logger.error(f"FASTQ alignment failed: {e.detail}")
        await _fail_step(job_client, f"FASTQ alignment failed: {e.detail}")
        raise
    except Exception as e:
        _cleanup_dir(output_dir)
        logger.exception(f"Error aligning FASTQ: {e}")
        await _fail_step(job_client, f"FASTQ alignment failed: {str(e)}")
        raise HTTPException(status_code=500, detail=f"FASTQ alignment failed: {str(e)}")
    finally:
        _cleanup_dir(work_dir)


# The reads of a few loci, not a genome: the CYP2D6 and UGT2B loci of a 30x genome
# are about 400,000 reads, some 40 MB unaligned. A cap keeps this route from being an
# unbounded alignment service beside /align-fastq, which has its own.
REALIGN_MAX_UPLOAD_BYTES = int(
    os.environ.get("REALIGN_MAX_UPLOAD_BYTES", str(2 * 1024 ** 3))
)


def _realign_bwa_stages(job_label, unaligned, paired, out_bam, work_dir):
    """The pipe that aligns an unaligned BAM with bwa mem, keeping its read groups.

    bwa reads FASTQ, so the reads go through samtools fastq with each one's RG tag in
    its comment, and bwa -C copies it back; the @RG lines go in with -H. A read the
    upload flags as failing QC (0x200) loses that flag on the way through FASTQ, and
    bcftools mpileup would then count it, so those reads are left out -- with their
    mates, which bwa -p would otherwise pair with the next read.
    """
    header = subprocess.run(
        ["samtools", "view", "-H", unaligned], capture_output=True, text=True
    )
    if header.returncode != 0:
        raise HTTPException(status_code=400, detail="The upload is not a readable BAM.")
    groups = [line for line in header.stdout.splitlines() if line.startswith("@RG\t")]
    header_file = None
    if groups:
        header_file = os.path.join(work_dir, "read_groups.txt")
        with open(header_file, "w", encoding="utf-8") as handle:
            handle.write("\n".join(groups) + "\n")
    failed = subprocess.run(
        ["samtools", "view", "-f", "0x200", unaligned], capture_output=True, text=True
    )
    names = sorted({line.split("\t", 1)[0] for line in failed.stdout.splitlines() if line})
    select = ["samtools", "view", "-u"]
    if names:
        names_file = os.path.join(work_dir, "qc_failed.txt")
        with open(names_file, "w", encoding="utf-8") as handle:
            handle.write("\n".join(names) + "\n")
        select += ["-N", "^" + names_file]
        logger.info(f"Job {job_label}: leaving out {len(names)} QC-failed read name(s)")
    align, mark = bwa_mem_pipeline(
        ["-"],
        out_bam,
        work_dir,
        header=header_file,
        interleaved=paired,
        comments=True,
    )
    return [
        [select + [unaligned], ["samtools", "fastq", "-T", "RG", "-"], *align],
        mark,
    ]


@app.post("/realign-reads")
async def realign_reads(
    file: UploadFile = File(...),
    # Pairs, read 1 and read 2 next to each other, or single-end reads.
    paired: bool = Form(True),
):
    """Align an unaligned BAM to the alignment reference; return the aligned BAM.

    For the PyPGx sidecar, which sends the reads of the loci GRCh38 also carries on
    ALT contigs (CYP2D6, UGT2B17/UGT2B15) when an uploaded alignment put them there:
    PyPGx reads main contigs only, and an aligner that is not ALT-aware splits these
    loci's reads between the two copies at mapping quality 0. Aligned here against the
    reference /align-fastq uses (main contigs plus GSTT1's ALT, what PyPGx requires),
    they come back where PyPGx looks. See docker/pypgx's realign_alt_loci.

    The upload must carry @RG lines and each read an RG tag: MarkDuplicatesSpark
    refuses reads without one. Each read keeps its RG tag through either aligner
    (_realign_bwa_stages says how, for bwa). Duplicates are marked for the reason
    /align-fastq gives. The BAM comes back in the response body; the caller sorts it
    with the rest.
    """
    engine = align_engine()
    missing = [p for p in [ALIGN_REFERENCE_FASTA] if not os.path.exists(p)]
    missing += missing_align_index(engine)
    if missing:
        raise _missing_index_refusal(engine, missing)
    local_job_id = str(uuid.uuid4())
    work_dir = tempfile.mkdtemp(dir=TEMP_DIR)
    try:
        # .bam: GATK picks the reader by extension.
        unaligned = os.path.join(work_dir, "unaligned.bam")
        written = 0
        with open(unaligned, "wb") as handle:
            while chunk := await file.read(UPLOAD_CHUNK_BYTES):
                written += len(chunk)
                if written > REALIGN_MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=(
                            "Re-alignment takes the reads of a few loci, up to "
                            f"{REALIGN_MAX_UPLOAD_BYTES // 1024 ** 3} GB; align a "
                            "whole FASTQ with /align-fastq."
                        ),
                    )
                handle.write(chunk)
        if not _looks_like_bam(unaligned):
            raise HTTPException(status_code=400, detail="The upload is not a BAM.")

        marked = os.path.join(work_dir, "marked.bam")
        if engine == "bwa":
            stages = await asyncio.to_thread(
                _realign_bwa_stages, local_job_id, unaligned, paired, marked, work_dir
            )
            async with _to_thread_semaphore:
                await asyncio.to_thread(_run_pipes, local_job_id, stages, "bwa mem")
        else:
            aligned = os.path.join(work_dir, "aligned.bam")
            async with _to_thread_semaphore:
                await asyncio.to_thread(_warm_index_image, local_job_id, ALIGN_INDEX_IMAGE)
                await asyncio.to_thread(
                    _run_align_step,
                    local_job_id,
                    spark_argv("BwaSpark", [
                        "-I", unaligned,
                        "-O", aligned,
                        "-R", ALIGN_REFERENCE_FASTA,
                        "--bwa-mem-index-image", ALIGN_INDEX_IMAGE,
                        "--single-end-alignment", "false" if paired else "true",
                        "--tmp-dir", work_dir,
                    ]),
                    "BwaSpark",
                )
                await asyncio.to_thread(
                    _run_align_step,
                    local_job_id,
                    spark_argv(
                        "MarkDuplicatesSpark",
                        ["-I", aligned, "-O", marked, "--tmp-dir", work_dir],
                    ),
                    "MarkDuplicatesSpark",
                )
        logger.info(
            f"Job {local_job_id}: re-aligned {written / 1024 ** 2:.1f} MB of "
            f"{'paired' if paired else 'single-end'} reads"
        )
        return FileResponse(
            marked,
            media_type="application/octet-stream",
            filename="realigned.bam",
            background=BackgroundTask(_cleanup_dir, work_dir),
        )
    except BaseException:
        _cleanup_dir(work_dir)
        raise


@app.post("/cram-to-bam")
async def cram_to_bam(
    file: Optional[UploadFile] = File(None),
    # Or the path of a file already on the shared /data volume, read in place.
    shared_input: Optional[str] = Form(None),
    reference_genome: str = Form("hg38"),
    patient_id: Optional[str] = Form(None),
    report_id: Optional[str] = Form(None),
    job_id: Optional[str] = Form(None),
    # gatk_cram_sam_to_bam, not gatk_cram_to_bam: one step name serves both this
    # endpoint and /sam-to-bam, because a job has one input type and only one of
    # them can ever run. That single name is what the app registers a template for
    # and maps to a stage -- a name nothing app-side knows makes the JobClient's
    # status update 404 and leaves the step at [pending] for its whole duration,
    # which is exactly what these two defaults used to spell. Latent rather than
    # live (main.nf always sends step_name alongside job_id, and no JobClient is
    # built without job_id), but a default that names a step nobody registers is a
    # trap for the next caller.
    step_name: Optional[str] = Form("gatk_cram_sam_to_bam")
):
    """
    Convert CRAM to a coordinate-sorted, indexed BAM.

    `samtools view -b -T <reference>` when the CRAM header already says
    `SO:coordinate` (the normal case), `samtools sort` when it does not. The result
    is always indexed, because every consumer of this endpoint's output -- PyPGx,
    GATK, OptiType-from-BAM -- needs a sorted indexed BAM, and `samtools index`
    itself only works on coordinate-sorted input.

    CRAM stores differences against a reference, so the reference FASTA is not
    optional: without the exact one the records cannot be decoded. A missing
    reference is therefore a hard 400 here rather than a file we cannot vouch for.
    """
    job_client = None
    work_dir = None
    output_dir = None
    try:
        name = _one_input(file, shared_input)
        # Initialize job client if Zaro Job PK is provided
        if job_id:
            try:
                job_client = JobClient(job_id=job_id, step_name=step_name)
                await job_client.start_step("Starting CRAM to BAM conversion")
            except Exception as e:
                logger.warning(f"Failed to initialize workflow client: {e}")
                job_client = None

        # Get reference path
        reference_path = REFERENCE_PATHS.get(reference_genome)
        if not reference_path:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Unsupported reference genome {reference_genome!r}; "
                    f"known references: {sorted(REFERENCE_PATHS)}"
                ),
            )
        if not os.path.exists(reference_path):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"CRAM decoding requires the {reference_genome} reference FASTA, "
                    f"which is not present at {reference_path}. Fetch the reference "
                    "before converting; a CRAM cannot be read without it."
                ),
            )

        # Save uploaded file. basename() alone kept a crafted name inside the work dir
        # but left every shell and glob metacharacter in it, which safe_upload_name()'s
        # own docstring calls out as insufficient -- and output_bam below is derived
        # from this name, so it carried them onto the *shared* volume as well.
        local_job_id = str(uuid.uuid4())
        work_dir = tempfile.mkdtemp(dir=TEMP_DIR)
        filename = safe_upload_name(name or "input.cram", local_job_id)
        input_path = os.path.join(work_dir, filename)
        # Output goes on the shared volume, not beside the input -- see
        # conversion_output_dir().
        output_dir = conversion_output_dir(local_job_id, job_id, patient_id)
        # stored_stem(), not os.path.splitext()[0]: safe_upload_name preserves
        # whichever allowlisted suffix arrived, including the two-part ones, so a
        # misdirected `.vcf.gz` post here would otherwise yield `<name>.vcf.bam`.
        output_bam = os.path.join(output_dir, f"{stored_stem(filename)}.bam")

        if shared_input is not None:
            _link_shared(shared_input, input_path)
        else:
            # Copied in chunks: a whole-genome CRAM does not fit in this container's
            # heap, and now that the conversion is real, whole-genome CRAMs arrive here.
            with open(input_path, "wb") as f:
                while chunk := await file.read(UPLOAD_CHUNK_BYTES):
                    f.write(chunk)

        logger.info(
            f"Job {local_job_id}: CRAM input at {input_path}"
            + (f" (linked to {shared_input})" if shared_input is not None else "")
        )

        # The caller picked the reference; check the file agrees before decoding it.
        await asyncio.to_thread(
            verify_reference_matches, local_job_id, input_path, reference_genome
        )
        # None: decode through the reference cache, with the CRAM's own sequences.
        decode_with = await asyncio.to_thread(
            verify_cram_reference_md5, local_job_id, input_path, reference_path
        )


        # to_thread, not a bare call: converting a whole-genome CRAM takes minutes to
        # hours, and a blocking subprocess here would stall the event loop -- taking
        # /health, and therefore the container's healthcheck, down with it. Gated by
        # _to_thread_semaphore: without it, the executor could hand out enough
        # concurrent sorts to exceed this container's memory limit -- see
        # TO_THREAD_CONCURRENCY_LIMIT above.
        async with _to_thread_semaphore:
            bam_size, index_path, sorted_here, records = await asyncio.to_thread(
                convert_to_indexed_bam,
                local_job_id,
                input_path,
                output_bam,
                work_dir,
                decode_with,
            )

        # Update workflow with completion
        if job_client:
            await job_client.log_progress("CRAM to BAM conversion completed", {
                "output_bam": output_bam,
                "bam_size_bytes": bam_size,
                "bam_index": index_path,
                "sorted": sorted_here,
                "records": records,
                "reference_genome": reference_genome
            })
            await job_client.complete_step("CRAM to BAM conversion completed successfully")

        return {
            "success": True,
            "job_id": local_job_id,
            "bam_path": output_bam,
            "bam": output_bam,  # Alternative field name
            "bam_index": index_path,
            "bam_size_bytes": bam_size,
            "sorted": sorted_here,
            "records": records,
            "message": f"Converted {filename} to a coordinate-sorted, indexed BAM"
        }

    except HTTPException as e:
        # Do not relabel a deliberate 4xx as a 500 on the way out.
        _cleanup_dir(output_dir)
        logger.error(f"CRAM to BAM conversion failed: {e.detail}")
        await _fail_step(job_client, f"CRAM to BAM conversion failed: {e.detail}")
        raise
    except Exception as e:
        _cleanup_dir(output_dir)
        logger.exception(f"Error in CRAM to BAM conversion: {e}")
        await _fail_step(job_client, f"CRAM to BAM conversion failed: {str(e)}")
        raise HTTPException(status_code=500, detail=f"CRAM to BAM conversion failed: {str(e)}")
    finally:
        # The input copy is never needed again, and it is now full size. Nothing has
        # ever deleted these, so a WGS run used to leave the input plus its output on
        # this container's writable layer indefinitely.
        _cleanup_dir(work_dir)


@app.post("/sam-to-bam")
async def sam_to_bam(
    file: Optional[UploadFile] = File(None),
    # Or the path of a file already on the shared /data volume, read in place.
    shared_input: Optional[str] = Form(None),
    reference_genome: str = Form("hg38"),
    patient_id: Optional[str] = Form(None),
    report_id: Optional[str] = Form(None),
    job_id: Optional[str] = Form(None),
    # Shares gatk_cram_sam_to_bam with /cram-to-bam -- see that endpoint's note.
    step_name: Optional[str] = Form("gatk_cram_sam_to_bam")
):
    """
    Convert SAM to a coordinate-sorted, indexed BAM.

    `samtools view -b` when the SAM header already says `SO:coordinate`, otherwise
    `samtools sort` -- which matters more here than for CRAM, since a SAM is quite
    often queryname-sorted or unsorted. The result is always indexed.

    No reference FASTA is involved: SAM carries its own @SQ header, so unlike CRAM
    this conversion is self-contained. `reference_genome` is accepted only because
    callers post the same form to every conversion route. A SAM with no header is
    rejected by samtools and surfaces here as a 500, not as an empty BAM.
    """
    job_client = None
    work_dir = None
    output_dir = None
    try:
        name = _one_input(file, shared_input)
        # Initialize job client if Zaro Job PK is provided
        if job_id:
            try:
                job_client = JobClient(job_id=job_id, step_name=step_name)
                await job_client.start_step("Starting SAM to BAM conversion")
            except Exception as e:
                logger.warning(f"Failed to initialize workflow client: {e}")
                job_client = None

        # Sanitised for the same reason as the CRAM route: basename() alone leaves
        # every shell and glob metacharacter in a name that reaches the shared volume.
        local_job_id = str(uuid.uuid4())
        work_dir = tempfile.mkdtemp(dir=TEMP_DIR)
        filename = safe_upload_name(name or "input.sam", local_job_id)
        input_path = os.path.join(work_dir, filename)
        # Shared volume, for the same reason as the CRAM route.
        output_dir = conversion_output_dir(local_job_id, job_id, patient_id)
        # stored_stem(), for the same reason as the CRAM route.
        output_bam = os.path.join(output_dir, f"{stored_stem(filename)}.bam")

        if shared_input is not None:
            _link_shared(shared_input, input_path)
        else:
            # Chunked for the same reason as the CRAM route: never buffer the upload.
            with open(input_path, "wb") as f:
                while chunk := await file.read(UPLOAD_CHUNK_BYTES):
                    f.write(chunk)

        logger.info(
            f"Job {local_job_id}: SAM input at {input_path}"
            + (f" (linked to {shared_input})" if shared_input is not None else "")
        )


        # Offloaded for the same reason as the CRAM route: do not block the loop.
        # No reference is passed: SAM carries its own @SQ header. Gated by
        # _to_thread_semaphore for the same reason as the CRAM route.
        async with _to_thread_semaphore:
            bam_size, index_path, sorted_here, records = await asyncio.to_thread(
                convert_to_indexed_bam,
                local_job_id,
                input_path,
                output_bam,
                work_dir,
                None,
            )

        # Update workflow with completion
        if job_client:
            await job_client.log_progress("SAM to BAM conversion completed", {
                "output_bam": output_bam,
                "bam_size_bytes": bam_size,
                "bam_index": index_path,
                "sorted": sorted_here,
                "records": records
            })
            await job_client.complete_step("SAM to BAM conversion completed successfully")

        return {
            "success": True,
            "job_id": local_job_id,
            "bam_path": output_bam,
            "bam": output_bam,  # Alternative field name
            "bam_index": index_path,
            "bam_size_bytes": bam_size,
            "sorted": sorted_here,
            "records": records,
            "message": f"Converted {filename} to a coordinate-sorted, indexed BAM"
        }

    except HTTPException as e:
        # Do not relabel a deliberate 4xx as a 500 on the way out.
        _cleanup_dir(output_dir)
        logger.error(f"SAM to BAM conversion failed: {e.detail}")
        await _fail_step(job_client, f"SAM to BAM conversion failed: {e.detail}")
        raise
    except Exception as e:
        _cleanup_dir(output_dir)
        logger.exception(f"Error in SAM to BAM conversion: {e}")
        await _fail_step(job_client, f"SAM to BAM conversion failed: {str(e)}")
        raise HTTPException(status_code=500, detail=f"SAM to BAM conversion failed: {str(e)}")
    finally:
        _cleanup_dir(work_dir)


# ---------------------------------------------------------------------------
# BCF -> bgzipped VCF (/bcf-to-vcf)
#
# BCF is the binary encoding of a VCF and holds exactly the same records, so this
# conversion is lossless: there is no reference to decode against (unlike CRAM),
# no sort decision to get wrong (unlike SAM) and no coordinate arithmetic
# (unlike the liftover above). It exists because the rest of the stack reads
# filenames rather than content -- docker/pharmcat's /genotype refuses any name
# that does not end .vcf/.vcf.gz/.vcf.bgz, and main.nf's PharmCAT curl ends in
# `|| true`, so a `.bcf` carried that far produces no PharmCAT output AND no
# error. Renaming the file was tried and reverted for exactly that reason; the
# bytes have to actually change, which is what this endpoint does.
# ---------------------------------------------------------------------------


def _looks_gzipped(path):
    """The gzip magic bytes, which every BGZF file starts with -- and so does plain gzip.

    The VCF-shaped counterpart of _looks_like_bam() above, and here for the same
    reason: `bcftools view -O z` that somehow wrote plain text (or an error
    document) where the compressed VCF belongs must not be reported as a
    successful conversion.

    Named for what it CHECKS, not for what the caller wants to be true. It was
    `_looks_like_bgzf`, which it never verified: BGZF is gzip with a `BC` extra
    subfield carrying the block size, and nothing here reads past byte 2. Both callers
    pass a `bcftools ... -O z` output, which is always genuinely BGZF, so the gap has no
    live consequence -- but a test named "a non-BGZF output is refused" was really
    pinning "plain text is refused", and neither the name nor the caller's message may
    claim a check that is not made. Verifying the framing means reading the extra field;
    do that here if a plain-gzip VCF ever reaches these paths.
    """
    try:
        with open(path, "rb") as handle:
            return handle.read(2) == b"\x1f\x8b"
    except OSError:
        return False


def vcf_has_records(path):
    """True as soon as one data line is found; stops reading there.

    Deliberately not count_vcf_records() below. That one reads the file to the
    end because the liftover needs an exact number for its reject-rate
    arithmetic; here the only question is "is this empty", and a whole-genome
    VCF is millions of lines of which none after the first changes the answer.
    """
    if not os.path.exists(path):
        return False
    with _open_vcf_text(path) as handle:
        for line in handle:
            if line.strip() and not line.startswith('#'):
                return True
    return False


def convert_bcf_to_vcf(job_label, input_path, output_vcf):
    """Convert a BCF to a bgzipped VCF, index it, and vouch for the result.

    Blocking -- call it through asyncio.to_thread under _to_thread_semaphore,
    exactly like the CRAM/SAM conversions and the liftover: `bcftools view` on a
    whole-genome BCF runs for minutes, and a blocking subprocess on the event
    loop would take /health (and with it the container healthcheck) down with it.

    Every failure path raises HTTPException and removes the output, so a caller
    that returns normally can promise `output_vcf` exists, is BGZF-framed and
    holds at least one variant record. An empty-but-valid VCF is a 422 rather
    than a success for the same reason convert_to_indexed_bam() refuses a
    zero-record BAM: downstream it reads as "no variants found", which is a
    clinical statement, not the truncated-or-wrong-input it actually is.

    argv lists, never shell=True: input_path derives from an uploaded filename.

    Deliberately NOT run through _fatal_stderr(): those markers were written for
    samtools' CRAM decoding, where htslib downgrades a wrong-reference decode to
    a warning and exits 0. Nothing in a BCF->VCF conversion has a reference to be
    wrong about, and the module's other bcftools call
    (rename_vcf_contigs_to_chr) does not use them either. The gates below --
    exit code, existence, non-empty, BGZF framing, at least one record -- are
    what a re-encode can actually fail.

    Returns:
        tuple: (VCF size in bytes, tabix index path or None)
    """
    argv = ['bcftools', 'view', '-O', 'z', '-o', output_vcf, input_path]
    logger.info(f"Job {job_label}: running {' '.join(argv)}")
    try:
        result = subprocess.run(argv, capture_output=True, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        _discard_output(output_vcf)
        message = f"bcftools could not be executed - check container configuration ({exc})"
        logger.error(f"Job {job_label}: {message}")
        raise HTTPException(status_code=500, detail=message)

    stderr = (result.stderr or b'').decode('utf-8', errors='replace').strip()

    if result.returncode != 0:
        _discard_output(output_vcf)
        message = f"bcftools view failed with exit code {result.returncode}: {stderr}"
        logger.error(f"Job {job_label}: {message}")
        raise HTTPException(status_code=500, detail=message)

    if not os.path.exists(output_vcf) or os.path.getsize(output_vcf) == 0:
        _discard_output(output_vcf)
        message = f"bcftools view exited 0 but wrote no VCF to {output_vcf}: {stderr}"
        logger.error(f"Job {job_label}: {message}")
        raise HTTPException(status_code=500, detail=message)

    if not _looks_gzipped(output_vcf):
        _discard_output(output_vcf)
        message = (
            f"bcftools view produced {output_vcf}, which is not compressed at all. "
            "Everything downstream opens it as bgzip, so refusing to treat this as "
            "a valid conversion."
        )
        logger.error(f"Job {job_label}: {message}")
        raise HTTPException(status_code=500, detail=message)

    if not vcf_has_records(output_vcf):
        _discard_output(output_vcf)
        message = (
            f"The conversion produced a valid but empty VCF (no variant records) "
            f"from {os.path.basename(input_path)}. That is a truncated or wrong "
            f"input, not a negative result -- shipping it would read downstream as "
            f"'no variants found'."
        )
        logger.error(f"Job {job_label}: {message}")
        raise HTTPException(status_code=422, detail=message)

    if stderr:
        logger.warning(f"Job {job_label}: bcftools stderr: {stderr}")

    # Tabix index. Best effort for the same reason as the liftover's step 4: the
    # pipeline re-indexes when no .tbi travels with the VCF, so a failed index is
    # a warning rather than a lost run. `bcftools index -t` writes the same .tbi
    # `tabix -p vcf` would (both are htslib); the standalone tabix binary is not
    # in this image, bcftools is.
    tbi_path = f"{output_vcf}.tbi"
    try:
        index_result = subprocess.run(
            ['bcftools', 'index', '-t', '-f', output_vcf],
            capture_output=True,
            check=False,
        )
        if index_result.returncode != 0 or not os.path.exists(tbi_path):
            index_stderr = (index_result.stderr or b'').decode('utf-8', errors='replace').strip()
            logger.warning(f"Job {job_label}: could not tabix-index {output_vcf}: {index_stderr}")
            tbi_path = None
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning(f"Job {job_label}: could not tabix-index {output_vcf}: {exc}")
        tbi_path = None

    size = os.path.getsize(output_vcf)
    logger.info(f"Job {job_label}: wrote {output_vcf} ({size} bytes)")
    return size, tbi_path


@app.post("/bcf-to-vcf")
async def bcf_to_vcf(
    file: UploadFile = File(...),
    reference_genome: str = Form("hg38"),
    patient_id: Optional[str] = Form(None),
    report_id: Optional[str] = Form(None),
    job_id: Optional[str] = Form(None),
    step_name: Optional[str] = Form("bcf_to_vcf")
):
    """
    Convert a BCF to a bgzipped, tabix-indexed VCF.

    `bcftools view -O z`, then `bcftools index -t`. BCF and VCF encode the same
    records, so nothing is lost and there is no accuracy caveat to report -- the
    output is the same call set the caller uploaded, in the encoding every other
    service in this stack can actually read.

    No reference FASTA is involved, so unlike the CRAM route this conversion is
    self-contained and cannot be pointed at the wrong build. `reference_genome`
    is accepted only because callers post the same form to every conversion
    route; it is not read. (Nor is the build checked here: a GRCh37 BCF is meant
    to arrive, be converted, and then go through /liftover-vcf, which does its
    own source_build validation.)
    """
    job_client = None
    work_dir = None
    output_dir = None
    try:
        # Initialize job client if Zaro Job PK is provided
        if job_id:
            try:
                job_client = JobClient(job_id=job_id, step_name=step_name)
                await job_client.start_step("Starting BCF to VCF conversion")
            except Exception as e:
                logger.warning(f"Failed to initialize workflow client: {e}")
                job_client = None

        # Sanitised for the same reason as every other route here: file.filename
        # is attacker-controlled and this name reaches subprocess argv and the
        # shared volume. See safe_upload_name's docstring.
        local_job_id = str(uuid.uuid4())
        work_dir = tempfile.mkdtemp(dir=TEMP_DIR)
        filename = safe_upload_name(file.filename or "input.bcf", local_job_id)
        input_path = os.path.join(work_dir, filename)
        # Output goes on the shared volume, not this container's /tmp -- the
        # caller is a Nextflow process in another container and the ./data bind
        # mount is the only filesystem both can see. See conversion_output_dir().
        output_dir = conversion_output_dir(local_job_id, job_id, patient_id)
        # stored_stem(), not splitext: a misdirected `.vcf.gz` post here would
        # otherwise yield `<name>.vcf.vcf.gz`.
        output_vcf = os.path.join(output_dir, f"{stored_stem(filename)}.vcf.gz")

        # Chunked for the same reason as the CRAM route: never buffer the upload.
        with open(input_path, "wb") as f:
            while chunk := await file.read(UPLOAD_CHUNK_BYTES):
                f.write(chunk)

        logger.info(f"Job {local_job_id}: Saved BCF file to {input_path}")


        # to_thread under the semaphore, exactly like the CRAM/SAM conversions
        # and the liftover: a whole-genome re-encode runs for minutes and must
        # not stall the event loop, and therefore /health.
        async with _to_thread_semaphore:
            vcf_size, index_path = await asyncio.to_thread(
                convert_bcf_to_vcf,
                local_job_id,
                input_path,
                output_vcf,
            )

        if job_client:
            await job_client.log_progress("BCF to VCF conversion completed", {
                "vcf_path": output_vcf,
                "vcf_size_bytes": vcf_size,
                "vcf_index": index_path
            })
            await job_client.complete_step("BCF to VCF conversion completed successfully")

        return {
            "success": True,
            "job_id": local_job_id,
            "vcf_path": output_vcf,
            "vcf": output_vcf,  # Alternative field name, matching the other routes
            "vcf_index": index_path,
            "vcf_size_bytes": vcf_size,
            "message": f"Converted {filename} to a bgzipped VCF"
        }

    except HTTPException as e:
        # Do not relabel a deliberate 4xx as a 500 on the way out.
        _cleanup_dir(output_dir)
        logger.error(f"BCF to VCF conversion failed: {e.detail}")
        await _fail_step(job_client, f"BCF to VCF conversion failed: {e.detail}")
        raise
    except Exception as e:
        _cleanup_dir(output_dir)
        logger.exception(f"Error in BCF to VCF conversion: {e}")
        await _fail_step(job_client, f"BCF to VCF conversion failed: {str(e)}")
        raise HTTPException(status_code=500, detail=f"BCF to VCF conversion failed: {str(e)}")
    finally:
        _cleanup_dir(work_dir)


# ---------------------------------------------------------------------------
# Consumer genotyping array -> GRCh38 VCF on PharmCAT's positions (/array-to-vcf)
#
# The whole conversion is `consumer_array`, which is pure over text and shared with the
# app so the pre-upload plan and this endpoint cannot disagree. What lives here is the
# I/O and the vouching.
#
# NOT a liftover lane, and that is the measured part: a chip's coordinates are GRCh37 and
# the obvious route is `bcftools convert --tsv2vcf` then /liftover-vcf, which SILENTLY
# DROPS rs6025 (Factor V Leiden) -- a homozygous-reference chip row is `REF=T ALT=.`, the
# reference allele differs between builds there, and Picard cannot swap a REF with an ALT
# that is not present. Seven of PharmCAT's 1,226 positions are exposed to it. A chip
# reports observed BASES, which belong to the DNA and not to a reference, so the rsID is
# the key and PharmCAT's own GRCh38 record supplies REF/ALT. No chain, no b37 reference,
# and the output is already on the positions PharmCAT will read.
#
# The output is deliberately restricted to PharmCAT's position list. Everything else on
# the chip is off-panel for every tool in this stack, and PyPGx does not run on this lane
# at all (its absent-is-reference reading is the original reason arrays were refused).
# ---------------------------------------------------------------------------


def contig_lengths_from_fai(fai_path):
    """{contig: length} from a FASTA index, or {} when it cannot be read.

    Only used to declare the contigs the output actually uses, so a missing .fai costs
    the header's `length=` attributes and nothing else -- PharmCAT's preprocessor
    normalizes against its own reference regardless.
    """
    lengths = {}
    try:
        with open(fai_path) as handle:
            for line in handle:
                fields = line.split('\t')
                if len(fields) >= 2:
                    try:
                        lengths[fields[0]] = int(fields[1])
                    except (TypeError, ValueError):
                        continue
    except OSError as exc:
        logger.warning(f"Could not read contig lengths from {fai_path}: {exc}")
    return lengths


def convert_array_to_vcf(job_label, input_path, work_dir, output_vcf, positions_path):
    """Read a vendor chip export onto PharmCAT's positions; counts for the report.

    Blocking -- call it through asyncio.to_thread under _to_thread_semaphore, like every
    other conversion here. A 600,000-row export is read once in Python, which is seconds,
    but the bgzip and index are subprocesses.

    Every failure path raises HTTPException, so a caller that returns normally can promise
    `output_vcf` exists, is BGZF-framed and holds at least one record.

    An export that maps to NO PharmCAT position is a 422, not an empty success: it means
    the file is not the chip it claims to be, or its rs identifiers are from a panel this
    release's PharmCAT does not read, and either way an empty VCF downstream reads as "no
    variants found" -- a clinical statement rather than the wrong-input it actually is.
    """
    if not os.path.exists(positions_path):
        raise HTTPException(
            status_code=400,
            detail=(
                f"PharmCAT's position list is not staged at {positions_path}, and this "
                "conversion reads a chip onto it. Stage the reference tree (see "
                "genome-downloader) before uploading a genotyping array."
            ),
        )

    with open(input_path, 'r', errors='replace') as handle:
        reading = consumer_array.array_genotypes(handle)
    if reading.vendor_shape is None:
        raise HTTPException(
            status_code=422,
            detail=(
                "No genotype rows could be read from this file. A genotype export is "
                "read from its header row (an rs identifier column and either a "
                "genotype column or two allele columns), or, with none, from four "
                "columns (rsid, chromosome, position, genotype) or five, the last two "
                f"being the two alleles. {reading.total:,} row(s) were examined."
            ),
        )

    with open(positions_path) as handle:
        by_rsid = consumer_array.positions_by_rsid(handle)
    # The strand the file is known to report: every consumer vendor writes the plus
    # strand; a PLINK fileset or an Illumina Forward/Top report has its strand
    # established from the data (consumer_array.map_to_positions).
    mapped = consumer_array.map_to_positions(
        reading.genotypes, by_rsid, strand=reading.strand
    )
    if not mapped.records:
        raise HTTPException(
            status_code=422,
            detail=(
                f"This {reading.vendor_shape} export carries no genotype at any of "
                f"PharmCAT's {len(by_rsid):,} rs-identified positions "
                f"({len(reading.genotypes):,} usable genotypes read, "
                f"{mapped.off_panel:,} of them off-panel). There is nothing to analyze, "
                "and an empty result would read downstream as 'no variants found'."
            ),
        )

    lengths = contig_lengths_from_fai(f"{REFERENCE_PATHS['hg38']}.fai")
    plain = os.path.join(work_dir, 'array.vcf')
    with open(plain, 'w') as handle:
        handle.write(
            consumer_array.vcf_text(mapped, lengths, sample=stored_stem(
                os.path.basename(input_path)) or 'SAMPLE')
        )
    _run_tool(
        job_label,
        ['bcftools', 'view', '-O', 'z', '-o', output_vcf, plain],
        'Compressing the converted array (bcftools view)',
    )
    if not os.path.exists(output_vcf) or os.path.getsize(output_vcf) == 0:
        raise HTTPException(
            status_code=500,
            detail=(
                "bcftools view exited 0 but wrote no bgzipped VCF from the converted "
                "array; refusing to treat this as a valid conversion."
            ),
        )
    if not _looks_gzipped(output_vcf):
        _discard_output(output_vcf)
        raise HTTPException(
            status_code=500,
            detail=f"The converted array {output_vcf} is not compressed at all.",
        )
    if not vcf_has_records(output_vcf):
        _discard_output(output_vcf)
        raise HTTPException(
            status_code=422,
            detail="The converted array is a valid but empty VCF (no records).",
        )

    index_path = f"{output_vcf}.tbi"
    try:
        indexed = subprocess.run(
            ['bcftools', 'index', '-t', '-f', output_vcf],
            capture_output=True,
            check=False,
        )
        if indexed.returncode != 0 or not os.path.exists(index_path):
            index_path = None
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning(f"Job {job_label}: could not index {output_vcf}: {exc}")
        index_path = None

    logger.info(
        f"Job {job_label}: {reading.vendor_shape} export -> {len(mapped.records)} of "
        f"PharmCAT's {len(by_rsid)} rs-identified positions "
        f"({len(reading.genotypes)} usable genotypes, {reading.no_calls} no-calls, "
        f"{reading.indels} indel-coded, {len(mapped.unmappable)} unmappable, "
        f"{mapped.strand_flipped} complemented, "
        f"{len(mapped.strand_ambiguous)} strand-ambiguous)"
    )
    return {
        'vcf_path': output_vcf,
        'vcf_index': index_path,
        'vcf_size_bytes': os.path.getsize(output_vcf),
        'vendor_shape': reading.vendor_shape,
        'n_rows_read': reading.total,
        'n_genotypes_usable': len(reading.genotypes),
        'n_no_calls': reading.no_calls,
        'n_indel_coded': reading.indels,
        'n_malformed': reading.malformed,
        'n_off_panel': mapped.off_panel,
        'n_unmappable': len(mapped.unmappable),
        'unmappable_rsids': mapped.unmappable[:20],
        'strand': reading.strand,
        'n_strand_flipped': mapped.strand_flipped,
        'n_strand_ambiguous': len(mapped.strand_ambiguous),
        'n_pharmcat_positions_rsid': len(by_rsid),
        'n_positions_carried': len(mapped.records),
        'genes_touched': dict(sorted(mapped.genes.items())),
    }


@app.post("/array-to-vcf")
async def array_to_vcf(
    file: UploadFile = File(...),
    reference_genome: str = Form("hg38"),
    patient_id: Optional[str] = Form(None),
    report_id: Optional[str] = Form(None),
    job_id: Optional[str] = Form(None),
    step_name: Optional[str] = Form("array_to_vcf"),
):
    """Convert a genotype export into a GRCh38 VCF on PharmCAT's positions.

    `reference_genome` is accepted because callers post the same form to every conversion
    route, and is not read: the output build is GRCh38 by construction, since the
    positions come from PharmCAT's own GRCh38 list rather than from the chip.
    """
    job_client = None
    work_dir = None
    output_dir = None
    try:
        if job_id:
            try:
                job_client = JobClient(job_id=job_id, step_name=step_name)
                await job_client.start_step(
                    "Reading the genotypes onto PharmCAT's positions"
                )
            except Exception as e:
                logger.warning(f"Failed to initialize workflow client: {e}")
                job_client = None

        local_job_id = str(uuid.uuid4())
        work_dir = tempfile.mkdtemp(dir=TEMP_DIR)
        filename = safe_upload_name(file.filename or "input.txt", local_job_id)
        input_path = os.path.join(work_dir, filename)
        output_dir = conversion_output_dir(local_job_id, job_id, patient_id)
        output_vcf = os.path.join(output_dir, f"{stored_stem(filename)}.vcf.gz")

        with open(input_path, "wb") as fh:
            while chunk := await file.read(UPLOAD_CHUNK_BYTES):
                fh.write(chunk)


        async with _to_thread_semaphore:
            result = await asyncio.to_thread(
                convert_array_to_vcf,
                local_job_id,
                input_path,
                work_dir,
                output_vcf,
                PHARMCAT_POSITIONS_PATH,
            )

        if job_client:
            await job_client.log_progress("Array conversion completed", result)
            # output_data, not just the message and the log event: only output_data
            # lands on the JobStep row, and app/utils/array_provenance.py reads these
            # ten names off it to tell the reader what THEIR file carried -- as
            # against the vendor-manifest figure the upload page quotes, which is an
            # upper bound over every revision of the chip. Without them the paragraph
            # cannot render at all, and the only coverage number in the report is the
            # manifest's.
            await job_client.complete_step(
                f"{result['n_positions_carried']} of PharmCAT's "
                f"{result['n_pharmcat_positions_rsid']} rs-identified positions carried",
                output_data={
                    key: result.get(key)
                    for key in (
                        "vendor_shape",
                        "n_positions_carried",
                        "n_pharmcat_positions_rsid",
                        "n_no_calls",
                        "n_indel_coded",
                        "n_unmappable",
                        "unmappable_rsids",
                        "strand",
                        "n_strand_flipped",
                        "n_strand_ambiguous",
                    )
                },
            )

        return {
            "success": True,
            "job_id": local_job_id,
            "vcf": result["vcf_path"],
            "message": (
                f"Read {result['vendor_shape']} export onto "
                f"{result['n_positions_carried']} of PharmCAT's positions"
            ),
            **result,
        }

    except HTTPException as e:
        _cleanup_dir(output_dir)
        logger.error(f"Array conversion failed: {e.detail}")
        await _fail_step(job_client, f"Array conversion failed: {e.detail}")
        raise
    except Exception as e:
        _cleanup_dir(output_dir)
        logger.exception(f"Error in array conversion: {e}")
        await _fail_step(job_client, f"Array conversion failed: {str(e)}")
        raise HTTPException(
            status_code=500, detail=f"Array conversion failed: {str(e)}"
        )
    finally:
        _cleanup_dir(work_dir)


# ---------------------------------------------------------------------------
# gVCF -> genotyped bgzipped VCF (/gvcf-to-vcf)
#
# Not a re-encode like /bcf-to-vcf above: a gVCF holds reference-confidence BLOCKS
# (`<NON_REF>` ALT alleles, `END`-spanning rows, `##GVCFBlock` headers) that no
# consumer in this stack reads. PharmCAT 3.4.0 does not mis-handle one either -- it
# DETECTS and REFUSES it (pcat/utilities.py:is_gvcf_file, which fires on a
# `.g.vcf`-shaped filename, on a `##GVCFBlock` header record, or on a data row whose
# ALT is `<NON_REF>`/`<*>`/`.` spanning more than one base), printing "... is a gVCF
# file, which is not currently supported". So the conversion has to produce a file
# that genuinely is not a gVCF, by content AND by name.
#
# Why bother, when the user could run GenotypeGVCFs themselves: a converted gVCF is
# BETTER than the plain VCF they would otherwise upload. Its reference-confidence
# blocks are CALLED data, so `--include-non-variant-sites` over PharmCAT's own
# position list yields real hom-ref genotypes at the PGx positions -- the thing the
# plain-VCF lane can only fabricate with PharmCAT's `--absent-to-ref`.
#
# Two passes, one output, measured on the live stack against a synthetic hg38 gVCF:
#
#   -L pharmcat_positions.vcf --include-non-variant-sites  1,362 rows   13 KB   2.4 s
#   -L pharmcat_regions.bed   --include-non-variant-sites  1,544,820 rows 4.8 MB 11.2 s
#   (no interval list, variants only)                          1 row   6.4 KB  2.0 s
#
# All three are accepted by PharmCAT and the first two both call 21/21 genes, so the
# BED is 350x the file for identical results -- and it costs PyPGx 2m29s per gene
# against 5.1s, which over ~20 genes is ~45 minutes of nothing. The positions VCF is
# the interval list; the BED is not a "more thorough" alternative.
#
# `bcftools convert --gvcf2vcf` was measured too and is NOT usable: it keeps the
# `<NON_REF>` alleles and the `##GVCFBlock` headers, so PharmCAT refuses its output.
# Nor is `bcftools view -e 'ALT="<NON_REF>"'`, which produced ZERO records: a GATK
# gVCF's variant rows carry ALT `A,<NON_REF>`, so that expression deletes the real
# variants along with the blocks.
# ---------------------------------------------------------------------------


# PharmCAT's own filename rule for "this is a gVCF", transcribed from
# pcat/utilities.py:is_gvcf_file. Matched against the BASENAME of anything this
# endpoint is about to hand back: a correct conversion published under a name like
# `sample.g.vcf.gz` is refused by PharmCAT on the name alone, whatever its content,
# and the failure arrives at the far end of the pipeline behind main.nf's `|| true`.
# Checking here turns that into a 500 at the step that caused it.
PHARMCAT_GVCF_NAME_RE = re.compile(r'\.(g|genomic)\.vcf(\.b?gz)?$', re.IGNORECASE)


# PharmCAT's position list in GRCh37 coordinates, so a GRCh37 gVCF can be genotyped at
# positions it actually contains.
#
# This is the whole reason a GRCh37 gVCF used to be refused. A gVCF's value is the
# reference-confidence pass emitted over PharmCAT's own position list, that list exists in
# GRCh38 coordinates only, and genotyping a GRCh37 file at GRCh38 positions selects the
# wrong loci SILENTLY -- GATK checks an interval list against the reference dictionary,
# not against biology. The two ways round it that were considered and rejected are in
# FileProcessor._refuse_grch37_gvcf: genotype at the wrong loci, or throw away the
# reference blocks and emit variants only, which degenerates to the plain VCF the user
# could have made themselves while the report still claims its hom-refs are called data.
#
# Lifting the LIST is the third way, and it is the one that keeps the lane's value.
# MEASURED 2026-11-12 with UCSC's hg38ToHg19 chain and Picard LiftoverVcf: all 1,226
# positions lift GRCh38 -> GRCh37, and all 1,226 lift back to the EXACT same GRCh38
# coordinate -- 0 rejected and 0 moved in either direction. 7 lift by REF/ALT swap, which
# costs nothing here because only the coordinates are used: GATK reads this file as an
# interval list.
#
# ALL-OR-NOTHING, deliberately. If the lift ever drops a position, the pass would run
# over a partial list and every dropped position would come back a no-call for a reason
# nobody could see in the output. So the derivation refuses unless the lifted list holds
# exactly as many records as the GRCh38 one.
#
# CACHED under /reference, keyed on the GRCh38 list's own SHA-256. That is what makes a
# PharmCAT bump safe: a new position list has a new digest, so it derives a new file and
# the stale one is simply never named again. Re-deriving costs one Picard run (~10 s at
# -Xmx4g; 3g OOMs).
GRCH37_POSITIONS_HEAP = '4g'


def _is_grch37(source_build):
    """Whether this build name means GRCh37, in any of the spellings that reach here.

    The app sends what the header inspector detected and main.nf passes it through, so
    'GRCh37', 'hg19' and 'b37' all arrive. Matched the same way main.nf's own liftover
    gate matches them, so the two cannot disagree about which files get lifted.
    """
    return str(source_build or '').strip().lower() in {'grch37', 'hg19', 'b37'}


def grch37_positions_path(positions_path, digest):
    """Where the GRCh37 copy of `positions_path` lives, for a GRCh38 list of `digest`."""
    stem = os.path.basename(positions_path).rsplit('.vcf', 1)[0]
    return os.path.join(
        os.path.dirname(positions_path), f'{stem}.GRCh37.{digest[:12]}.vcf'
    )


def derive_grch37_positions(job_label, positions_path, work_dir):
    """PharmCAT's position list in GRCh37 coordinates; its path. Cached.

    Blocking (a Picard run), so call it from the same to_thread the conversion uses.

    Raises HTTPException rather than returning a partial list: see the ALL-OR-NOTHING
    note above. A file that already exists for this digest is returned untouched, so the
    first GRCh37 gVCF of a release pays for it and the rest do not.
    """
    with open(positions_path, 'rb') as handle:
        digest = hashlib.sha256(handle.read()).hexdigest()
    cached = grch37_positions_path(positions_path, digest)
    wanted = count_vcf_records(positions_path)
    if os.path.exists(cached):
        have = count_vcf_records(cached)
        if have == wanted:
            logger.info(
                f"Job {job_label}: reusing the GRCh37 position list at {cached} "
                f"({have} records)"
            )
            return cached
        # A cache file that disagrees with the list it was derived from is not a cache
        # hit; it is a file to replace. Truncated by a full disk, most likely.
        logger.warning(
            f"Job {job_label}: {cached} holds {have} of {wanted} positions; re-deriving"
        )

    chain = LIFTOVER_CHAIN_PATHS.get(('GRCh38', 'GRCh37'))
    if not chain or not os.path.exists(chain):
        raise HTTPException(
            status_code=400,
            detail=(
                f"The GRCh38->GRCh37 liftover chain is not staged at {chain}, and it is "
                "what expresses PharmCAT's positions in this file's coordinates. Stage "
                "the reference tree (genome-downloader fetches it) before uploading a "
                "GRCh37 gVCF."
            ),
        )
    mismatch = pinned_mismatch(
        chain, REVERSE_CHAIN_SHA256, "The GRCh38->GRCh37 liftover chain"
    )
    if mismatch:
        raise HTTPException(status_code=500, detail=mismatch)

    reference = REFERENCE_PATHS['hg19']
    if not os.path.exists(reference):
        raise HTTPException(
            status_code=400,
            detail=(
                f"The GRCh37 reference is not staged at {reference}; LiftoverVcf needs "
                "it to write the lifted position list."
            ),
        )
    ensure_sequence_dictionary(reference)

    lifted = os.path.join(work_dir, 'pharmcat_positions.GRCh37.vcf')
    rejected = os.path.join(work_dir, 'pharmcat_positions.GRCh37.rejected.vcf')
    _run_tool(
        job_label,
        [
            'gatk', '--java-options', f'-Xmx{GRCH37_POSITIONS_HEAP}', 'LiftoverVcf',
            '-I', positions_path,
            '-O', lifted,
            '--CHAIN', chain,
            '-R', reference,
            '--REJECT', rejected,
            '--WARN_ON_MISSING_CONTIG', 'true',
            # Only the coordinates are read from this file -- GATK takes it as an
            # interval list -- so a swapped REF/ALT is not a problem to recover from,
            # it is a position to keep. 7 of the 1,226 need this.
            '--RECOVER_SWAPPED_REF_ALT', 'true',
        ],
        "Expressing PharmCAT's positions in GRCh37 coordinates (Picard LiftoverVcf)",
    )
    got = count_vcf_records(lifted)
    if got != wanted:
        dropped = count_vcf_records(rejected) if os.path.exists(rejected) else None
        raise HTTPException(
            status_code=500,
            detail=(
                f"Expressing PharmCAT's {wanted} positions in GRCh37 coordinates "
                f"yielded {got}"
                + (f" ({dropped} rejected)" if dropped is not None else "")
                + ". Genotyping over a partial list would turn every dropped position "
                "into a no-call with nothing in the output to explain it, so this is "
                "refused instead. All 1,226 lifted cleanly when measured, so a shortfall "
                "means the chain or the position list has changed."
            ),
        )
    # Staged on the DESTINATION filesystem and then renamed, not moved across one.
    # work_dir is under TEMP_DIR and the cache sits on the /reference bind mount, so a
    # bare os.replace between them raises EXDEV -- the same trap run_liftover_pipeline
    # documents for its MT passthrough. shutil.move would work but copies, and a copy is
    # not atomic: a second job deriving at the same time could read a half-written list
    # as a cache hit. Renaming within one filesystem is atomic, so a reader sees either
    # the old file or a complete new one. (The count check on the cache-hit path above is
    # the second line of defence, for a file truncated some other way.)
    # mkstemp in the destination directory, not a pid-suffixed name: two gatk-api
    # containers (or one restarted inside the same pid namespace) can share a pid, and
    # the point of staging is that no two writers collide.
    handle, staging = tempfile.mkstemp(
        dir=os.path.dirname(cached), prefix=f"{os.path.basename(cached)}.partial."
    )
    os.close(handle)
    try:
        shutil.copyfile(lifted, staging)
        os.replace(staging, cached)
    finally:
        if os.path.exists(staging):
            os.unlink(staging)
    logger.info(
        f"Job {job_label}: derived {cached} ({got} of {wanted} positions, all of them)"
    )
    return cached


def count_vcf_records(path):
    """Data rows in a VCF, reading plain or gzipped text. 0 when it cannot be read."""
    try:
        with open(path, 'rb') as probe:
            opener = gzip.open if probe.read(2) == b'\x1f\x8b' else open
        with opener(path, 'rt', errors='replace') as handle:
            return sum(1 for line in handle if line.strip() and not line.startswith('#'))
    except OSError as exc:
        logger.warning(f"Could not count records in {path}: {exc}")
        return 0


def build_genotype_gvcfs_argv(
    reference_path,
    input_path,
    output_path,
    intervals=None,
    exclude_intervals=None,
    include_non_variant=False,
    min_confidence=None,
):
    """Build the GATK GenotypeGVCFs command as an argv list.

    A list, never a shell string: input_path derives from an uploaded filename.

    Flag notes:
      -R / -V / -O     reference FASTA, input gVCF, output VCF. A `.vcf.gz` output is
                       written as BGZF by htsjdk, i.e. already bgzipped.
      -L / -XL         include / exclude an interval list. GATK accepts a VCF as an
                       interval list directly (verified with pharmcat_positions.vcf),
                       so the two passes below can be exact complements of each other
                       and `bcftools concat -a` of the pair has no duplicates by
                       construction.
      --include-non-variant-sites
                       emit a row for every position in the interval list, not only
                       the variant ones. This is the entire point of the endpoint: the
                       hom-ref rows it writes come from the gVCF's own
                       reference-confidence blocks, so they are called data. Only ever
                       passed with -L; without an interval list it means "every base
                       in the genome".
      --standard-min-confidence-threshold-for-calling (min_confidence)
                       passed only for the PGx pass, as 0; the variant pass keeps
                       GATK's default of 30. At 30 GATK does not no-call a variant that
                       fails the threshold: it writes it as a reference-block row, 0/0
                       with the het's own GQ as RGQ. Measured 2026-09-27 on a panel
                       gVCF: CYP4F2 rs4020346, the caller's 0/1 with 5 of 34 reads alt
                       and QUAL 15.6, came out `T . 0.12 GT:DP:RGQ 0/0:34:23` --
                       indistinguishable from covered reference, while the sample's WGS
                       shows the site uncertain. At 0 the row keeps its ALT, AD, GQ and
                       QUAL, and rewrite_homref_to_pharmcat_alleles judges it: a variant
                       below QUAL 30 or GQ 20 is a no-call, not a call and not reference.
    """
    argv = [
        'gatk', 'GenotypeGVCFs',
        '-R', reference_path,
        '-V', input_path,
        '-O', output_path,
    ]
    if intervals:
        argv += ['-L', str(intervals)]
    if exclude_intervals:
        argv += ['-XL', str(exclude_intervals)]
    if include_non_variant:
        argv += ['--include-non-variant-sites']
    if min_confidence is not None:
        argv += ['--standard-min-confidence-threshold-for-calling', str(min_confidence)]
    return argv


def read_vcf_positions(path, limit=100000):
    """The set of DISTINCT (CHROM, POS) keys in a (possibly bgzipped) VCF.

    Bounded: it stops at `limit` keys. Deliberately only ever called on
    pharmcat_positions.vcf (1,226 records), but the cap keeps a mistaken caller from
    building a set of tens of millions of tuples in a process that also holds a GATK
    heap. Returns an empty set for a missing file.
    """
    if not os.path.exists(path):
        return set()
    seen = set()
    with _open_vcf_text(path) as handle:
        for line in handle:
            if not line.strip() or line.startswith('#'):
                continue
            fields = line.split('\t', 2)
            if len(fields) < 2:
                continue
            seen.add((fields[0], fields[1]))
            if len(seen) >= limit:
                break
    return seen


def count_positions_with_calls(positions, called_path):
    """How many of `positions` the emitted VCF actually carries a GENOTYPE for.

    An INTERSECTION, not a row count, and that distinction is the whole honesty of the
    figure this feeds. Counting rows in the all-sites pass was tried and is wrong twice
    over:

    * It over-counts. GATK derives an interval from a VCF record as
      `start .. start + len(REF) - 1`, and pharmcat_positions.vcf carries multi-base-REF
      records (a 20-base indel anchor, say). With --include-non-variant-sites each such
      interval emits one row PER BASE, at positions that are not themselves in
      PharmCAT's list -- which is why the measured run produced 1,362 rows from a 1,226
      record list. The report would then print "1,362 of PharmCAT's 1,226 positions",
      and, worse, a clamped "0 were not covered" that HIDES real missing coverage.
    * It counts no-calls as coverage. --include-non-variant-sites emits a row for every
      position in the interval list, including ones the gVCF had no block for; those
      come out `./.`. Counting them would report full coverage for a file that covered
      nothing, which is the exact fabrication this lane exists to avoid making.

    So a position counts only when a row at that key carries at least one called allele.
    Single-sample is enforced at upload (FileProcessor.process_upload), so column 10 is
    the sample and its first FORMAT field is the genotype.
    """
    if not positions or not os.path.exists(called_path):
        return 0
    covered = set()
    with _open_vcf_text(called_path) as handle:
        for line in handle:
            if not line.strip() or line.startswith('#'):
                continue
            fields = line.rstrip('\n').split('\t')
            if len(fields) < 10:
                continue
            key = (fields[0], fields[1])
            if key not in positions or key in covered:
                continue
            genotype = fields[9].split(':', 1)[0]
            # `./.`, `.|.` and a bare `.` are all no-calls; anything with a digit in it
            # is a real allele index, hom-ref included -- which is the point of the pass.
            if any(char.isdigit() for char in genotype):
                covered.add(key)
    return len(covered)


# What a row of the PGx pass says. The pass runs at GATK's calling threshold 0 (see
# build_genotype_gvcfs_argv), so every row still says what the gVCF's caller said, and
# this lane applies the thresholds itself -- the aligned lanes' bar (see
# genotype_pharmcat_positions in the pypgx wrapper), plus GATK's own QUAL >= 30 for a
# variant:
#
#   * a reference-block row (ALT `.`, 0/0) is reference with RGQ >= 20 and >= 7 reads;
#   * a 0/0 row on a variant record is reference with RGQ (or GQ) >= 20, >= 7 reads for
#     the reference and next to none for anything else (none below 20 reads, 5% from 20
#     up) -- the site had reads for another allele, so its counts decide;
#   * a row with a non-reference allele is a variant with GQ >= 20 and QUAL >= 30
#     (GATK's own default calling threshold);
#   * anything else is uncertain, and a missing allele is missing.
#
# A row can look like confident reference and still sit inside a deletion called
# upstream: GATK writes such a position as a forced 0/0 (`C . inf GT:DP:RGQ 0/0:32:99`,
# RGQ being the deletion's own GQ). That is not decided here, from the row, but from the
# gVCF's own records (contested_spans): a forced row under a deletion the caller called
# is contested, one under a deletion it genotyped 0/0 with no reads for it is not --
# HaplotypeCaller writes such records in repeats, and the position is reference.
GVCF_MIN_RGQ = 20
GVCF_MIN_REF_READS = 7
GVCF_MAX_OTHER_FRACTION = 0.05
GVCF_MIN_VARIANT_GQ = 20
GVCF_MIN_VARIANT_QUAL = 30


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _allowed_other_reads(total):
    return int(total * GVCF_MAX_OTHER_FRACTION)


def _gvcf_row_status(fields):
    """'reference', 'variant', 'uncertain' or 'missing', for one row of the PGx pass."""
    if len(fields) < 10:
        return 'missing'
    fmt = dict(zip(fields[8].split(':'), fields[9].split(':')))
    alleles = fmt.get('GT', '.').replace('|', '/').split('/')
    if any(a in ('', '.') for a in alleles):
        return 'missing'

    if any(a != '0' for a in alleles):
        gq = _as_int(fmt.get('GQ'))
        qual = _as_float(fields[5])
        if (
            gq is not None and gq >= GVCF_MIN_VARIANT_GQ
            and qual is not None and qual >= GVCF_MIN_VARIANT_QUAL
        ):
            return 'variant'
        return 'uncertain'

    quality = _as_int(fmt.get('RGQ', fmt.get('GQ')))
    if quality is None or quality < GVCF_MIN_RGQ:
        return 'uncertain'
    if fields[4] == '.':
        depth = _as_int(fmt.get('DP')) or 0
        return 'reference' if depth >= GVCF_MIN_REF_READS else 'uncertain'
    reads = [_as_int(v) for v in fmt.get('AD', '.').split(',')]
    if not reads or reads[0] is None:
        return 'uncertain'
    other = sum(r for r in reads[1:] if r)
    if reads[0] >= GVCF_MIN_REF_READS and other <= _allowed_other_reads(reads[0] + other):
        return 'reference'
    return 'uncertain'


def _is_pure_insertion(ref, alt):
    """True when ALT only adds bases to REF: no reference base changes identity."""
    if not alt or alt.startswith('<') or alt in ('*', '.') or len(alt) <= len(ref):
        return False
    while ref and alt and ref[-1] == alt[-1]:
        ref, alt = ref[:-1], alt[:-1]
    while ref and alt and ref[0] == alt[0]:
        ref, alt = ref[1:], alt[1:]
    return not ref and bool(alt)


def contested_spans(gvcf_record_lines):
    """[(chrom, start, end, insertion_only)] of gVCF records that argue against reference.

    A record contests every base of its REF span when its genotype carries an allele
    other than the reference, when its reads for such alleles are beyond the 5%
    allowance, or when it has no genotype at all. The PGx pass cannot see these when
    they start upstream of a PharmCAT position: GenotypeGVCFs with -L emits only
    records that START in an interval, and writes the covered position as a forced
    0/0. So they are read from the staged gVCF itself (see gvcf_contested_spans), not
    from either pass -- the variant pass drops such a deletion when its QUAL is below
    30, though its GQ may still be 20 or more.

    `insertion_only` is true when every allele doing the contesting only adds bases
    (`GGTG>GGTGT`). An insertion changes the identity of no reference base, so it does
    not contest a single-base PharmCAT SNV under it; it still contests any PharmCAT
    record with more than one base, since in a repeat an insertion can be written at
    any point of it. Review found `GGTG G,GGTGT 0/2` -- only the insertion carried --
    no-calling an SNV inside the GGTG.

    Reference blocks (ALT `<NON_REF>` or `<*>` only) contest nothing. Pure over text,
    so it is tested without bcftools.
    """
    spans = []
    for line in gvcf_record_lines:
        if not line.strip() or line.startswith('#'):
            continue
        f = line.rstrip('\n').split('\t')
        pos = _as_int(f[1]) if len(f) >= 10 else None
        if pos is None:
            continue
        alts = f[4].split(',')
        real = {i + 1 for i, a in enumerate(alts) if a not in ('<NON_REF>', '<*>', '.')}
        if not real:
            continue
        fmt = dict(zip(f[8].split(':'), f[9].split(':')))
        gt = fmt.get('GT', '.').replace('|', '/').split('/')
        span = (f[0], pos, pos + len(f[3]) - 1)
        if any(a in ('', '.') for a in gt):
            spans.append(span + (False,))
            continue
        carried = {_as_int(a) for a in gt} & real
        reads = [_as_int(v) or 0 for v in fmt.get('AD', '').split(',') if v != '']
        ref_reads = reads[0] if reads else 0
        other = sum(r for i, r in enumerate(reads) if i in real)
        contesting = set(carried)
        if other > _allowed_other_reads(ref_reads + other):
            contesting |= {i for i, r in enumerate(reads) if i in real and r > 0}
        if contesting:
            insertion_only = all(_is_pure_insertion(f[3], alts[i - 1]) for i in contesting)
            spans.append(span + (insertion_only,))
    return spans


def gvcf_contested_spans(job_label, staged_gvcf, positions_path, work_dir):
    """contested_spans over the staged gVCF's records that overlap a PharmCAT record.

    `bcftools view -R` of PharmCAT's record spans with --regions-overlap record, which
    includes a record starting upstream whose REF reaches into a span (verified with
    bcftools 1.24: a TTGTCTG>T record at 95 is returned for a span at 99). Through the
    tabix index, so a whole-genome gVCF is not streamed.
    """
    bed = os.path.join(work_dir, 'pharmcat_spans.bed')
    with _open_vcf_text(positions_path) as handle, open(bed, 'w', encoding='utf-8') as out:
        for line in handle:
            if not line.strip() or line.startswith('#'):
                continue
            f = line.rstrip('\n').split('\t')
            pos = _as_int(f[1]) if len(f) >= 4 else None
            if pos is not None:
                out.write(f"{f[0]}\t{pos - 1}\t{pos - 1 + len(f[3])}\n")
    overlapping = os.path.join(work_dir, 'pharmcat_span_records.txt')
    _run_tool(
        job_label,
        [
            'bcftools', 'view', '-H', '-R', bed, '--regions-overlap', 'record',
            '-o', overlapping, staged_gvcf,
        ],
        "Reading the gVCF's records at PharmCAT's positions (bcftools view)",
    )
    if not os.path.exists(overlapping):
        return []
    with _open_vcf_text(overlapping) as handle:
        return contested_spans(handle)


# Which of PyPGx's genes the gVCF has reads over. The genotyped VCF keeps no reference
# blocks: outside PharmCAT's positions it holds variants only, so a gene the sample
# matches the reference over has no record in it, exactly like a gene the gVCF never
# covered. PyPGx reads both as reference; the pypgx wrapper, given no coverage
# evidence, calls neither (its genes_without_genotypes). The blocks are that evidence,
# so it is read here and written into the output's header as the alignment lanes write
# it (pypgx_wrapper's UNCOVERED_GENES_HEADER_KEY); the wrapper then calls every gene
# with reads, as it does for an alignment. The two keys are spelled again in
# docker/pypgx/pypgx_wrapper.py; tests/test_pypgx_vcf_without_genotypes.py keeps the
# copies equal.
UNCOVERED_GENES_HEADER_KEY = "ZaroPGx_uncovered_genes"
COVERAGE_MEASURED_ON_HEADER_KEY = "ZaroPGx_coverage_measured_on"
# "GENE:contig" for each gene whose contig the gVCF's reference does not have (GSTT1,
# on 22_KI270879v1_alt, for a gVCF made against a GRCh38 without ALT contigs): no
# reads there is not "not sequenced, or deleted".
OFF_REFERENCE_HEADER_KEY = "ZaroPGx_genes_off_reference"
# For each gene with a record with reads in its region, its allele-defining positions
# under none, "GENE:POS;POS,..." or ".": a neighbour's reads in a gene's region are not
# reads at it (UGT1A4's and UGT1A6's regions span UGT1A1's exon 1). The wrapper reads
# such a position as having no genotype (its position_evidence).
POSITIONS_WITHOUT_READS_HEADER_KEY = "ZaroPGx_positions_without_reads"
# The genes whose positions were measured here, "GENE,GENE": the line above says
# nothing about a gene this side never measured, and the wrapper reads PyPGx's own
# tables, which hold MT-RNR1, where this side reads the lexicon's, which do not. The
# wrapper vouches for no position of a gene not named (its unmeasured_note).
POSITIONS_MEASURED_HEADER_KEY = "ZaroPGx_positions_measured_for"


def pypgx_gene_table_path():
    """PyPGx's gene table: copied beside this module in the image, the repo's otherwise.

    lexicon/gene-table.csv is PyPGx 0.28.0's own table without MT-RNR1, which no gene
    set asks PyPGx for (the mtDNA sidecar calls it); this image has no PyPGx to read
    it from. Dockerfile.gatk-api copies it in. MT-RNR1 is therefore not measured here,
    and POSITIONS_MEASURED_HEADER_KEY says so.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    for candidate in (
        os.path.join(here, "pypgx-gene-table.csv"),
        os.path.join(here, "..", "..", "lexicon", "gene-table.csv"),
    ):
        if os.path.isfile(candidate):
            return candidate
    return os.path.join(here, "pypgx-gene-table.csv")


def pypgx_allele_table_path():
    """PyPGx's allele table, found as pypgx_gene_table_path finds the gene table.

    lexicon/allele-table.csv is PyPGx 0.28.0's own; Dockerfile.gatk-api copies it in.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    for candidate in (
        os.path.join(here, "pypgx-allele-table.csv"),
        os.path.join(here, "..", "..", "lexicon", "allele-table.csv"),
    ):
        if os.path.isfile(candidate):
            return candidate
    return os.path.join(here, "pypgx-allele-table.csv")


def pypgx_gene_positions_grch38(gene_table, allele_table):
    """{gene: [(contig, start, end)]}: the GRCh38 positions PyPGx defines each gene's
    star alleles at, 0-based half-open over each defining variant's REF, for the genes
    it calls from small variants. pypgx_wrapper's load_gene_positions, spelled again
    (no PyPGx here); tests/test_pypgx_vcf_without_genotypes.py keeps them equal."""
    import csv

    with open(gene_table, newline="", encoding="utf-8") as fh:
        genes = {
            row["Gene"].strip().upper()
            for row in csv.DictReader(fh)
            if (row.get("GRCh38Region") or "").strip()
            and (row.get("Variants") or "").strip().upper() == "TRUE"
        }
    ends = {}
    with open(allele_table, newline="", encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            gene = row["Gene"].strip().upper()
            if gene not in genes:
                continue
            for variant in (row.get("GRCh38Core") or "").split(","):
                parts = variant.strip().split("-")
                if len(parts) != 4:  # "N/A": an allele without a variant
                    continue
                key = (parts[0], int(parts[1]))
                end = key[1] - 1 + max(len(parts[2]), 1)
                spans = ends.setdefault(gene, {})
                spans[key] = max(spans.get(key, 0), end)
    return {
        gene: sorted((contig, pos - 1, end) for (contig, pos), end in spans.items())
        for gene, spans in ends.items()
    }


def pypgx_gene_spans_grch38(table_path):
    """[(contig, start, end, gene)] for each gene's GRCh38Region, as a BED reads them.

    PyPGx slices the VCF to "contig:start-end" through pysam's fetch(contig, start,
    end), which takes start 0-based: the same numbers are a BED interval. The contig is
    PyPGx's, unprefixed.
    """
    import csv

    spans = []
    with open(table_path, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            region = (row.get("GRCh38Region") or "").strip()
            if not region:
                continue
            contig, _, span = region.rpartition(":")
            start, _, end = span.partition("-")
            spans.append((contig, int(start), int(end), row["Gene"].strip().upper()))
    return spans


def _pypgx_contig(name):
    """A contig's name as PyPGx's table spells it: no "chr", the mitochondrion "M"."""
    base = name[len("chr") :] if name.startswith("chr") else name
    return "M" if base in ("M", "MT") else base


def _gvcf_record_has_reads(fields):
    """True when a gVCF record says reads were seen: a called genotype over depth > 0.

    A GATK block over a stretch with no reads is `0/0` with DP 0 (and GQ 0), so the
    genotype alone is not enough. DP, or a block's MIN_DP where it has no DP; a record
    with neither is taken at its genotype.
    """
    if len(fields) < 10:
        return False
    fmt = dict(zip(fields[8].split(":"), fields[9].split(":")))
    if not any(char.isdigit() for char in fmt.get("GT", ".")):
        return False
    depth = _as_int(fmt.get("DP"))
    if depth is None:
        depth = _as_int(fmt.get("MIN_DP"))
    return depth is None or depth > 0


def genes_without_gvcf_reads(gvcf_record_lines, spans):
    """The genes in `spans` that no gVCF record with reads overlaps (gvcf_reads_over)."""
    return gvcf_reads_over(gvcf_record_lines, spans, {})[0]


def gvcf_reads_over(gvcf_record_lines, spans, positions):
    """(the genes in `spans` that no gVCF record with reads overlaps, and {gene: [POS]}
    of each other gene's `positions` that none overlaps). Pure over text.

    A record's extent is its INFO END for a block, its REF otherwise; a block that
    starts upstream of a gene and runs into it covers the gene. One record with reads
    is enough, as one read is for an alignment (uncovered_genes_in_alignment): the
    question is whether anything was sequenced there, not how well. The same for a
    position: one record with reads over it.
    """
    import bisect

    by_contig = {}
    for contig, start, end, gene in spans:
        by_contig.setdefault(_pypgx_contig(contig), []).append((start, end, gene))
    at = {}
    for gene, gene_positions in positions.items():
        for contig, start, end in gene_positions:
            at.setdefault(_pypgx_contig(contig), []).append((start, end, gene))
    for listed in at.values():
        listed.sort()
    starts = {c: [p[0] for p in listed] for c, listed in at.items()}
    longest = {c: max(e - s for s, e, _ in listed) for c, listed in at.items()}
    covered = set()
    read_at = set()
    for line in gvcf_record_lines:
        if not line.strip() or line.startswith("#"):
            continue
        f = line.rstrip("\n").split("\t")
        contig = _pypgx_contig(f[0])
        genes = by_contig.get(contig)
        pos = _as_int(f[1]) if len(f) >= 10 else None
        if not genes or pos is None or not _gvcf_record_has_reads(f):
            continue
        info_end = next(
            (
                _as_int(item[len("END=") :])
                for item in f[7].split(";")
                if item.startswith("END=")
            ),
            None,
        )
        start, end = pos - 1, info_end or (pos - 1 + len(f[3]))
        for gene_start, gene_end, gene in genes:
            if start < gene_end and end > gene_start:
                covered.add(gene)
        listed = at.get(contig) or []
        i = bisect.bisect_left(starts.get(contig) or [], end)
        while i > 0:
            i -= 1
            p_start, p_end, gene = listed[i]
            if p_start < start - longest[contig]:
                break
            if start < p_end and end > p_start:
                read_at.add((gene, p_start))
    uncovered = sorted({gene for _, _, _, gene in spans} - covered)
    without = {}
    for gene, gene_positions in positions.items():
        if gene in uncovered:
            continue
        unread = [s + 1 for _, s, _ in gene_positions if (gene, s) not in read_at]
        if unread:
            without[gene] = unread
    return uncovered, without


def gvcf_coverage(job_label, staged_gvcf, table_path, allele_table, work_dir):
    """gvcf_reads_over the staged gVCF's records in PyPGx's GRCh38 regions: the genes
    with no reads, the other genes' positions with none, and the genes whose positions
    were measured (POSITIONS_MEASURED_HEADER_KEY).

    `bcftools view -R` with --regions-overlap record, so a block starting upstream is
    returned, through the tabix index. Each region is listed under both namings, `1`
    and `chr1`: bcftools 1.24 skips a region on a contig the file does not have.
    """
    for path, name in ((table_path, "gene"), (allele_table, "allele")):
        if not os.path.isfile(path):
            raise HTTPException(
                status_code=500,
                detail=(
                    f"PyPGx's {name} table is not at {path}. The gVCF conversion "
                    "records which PyPGx genes and positions the gVCF has reads over, "
                    "and cannot without it. It is copied into the gatk-api image from "
                    f"lexicon/{name}-table.csv; rebuild the image."
                ),
            )
    spans = pypgx_gene_spans_grch38(table_path)
    positions = pypgx_gene_positions_grch38(table_path, allele_table)
    bed = os.path.join(work_dir, "pypgx_genes.bed")
    with open(bed, "w", encoding="utf-8") as out:
        for contig, start, end, _ in spans:
            for name in (contig, f"chr{contig}"):
                out.write(f"{name}\t{start}\t{end}\n")
    overlapping = os.path.join(work_dir, "pypgx_gene_records.txt")
    _run_tool(
        job_label,
        [
            "bcftools",
            "view",
            "-H",
            "-R",
            bed,
            "--regions-overlap",
            "record",
            "-o",
            overlapping,
            staged_gvcf,
        ],
        "Reading the gVCF's records over PyPGx's genes (bcftools view)",
    )
    if not os.path.exists(overlapping):
        return sorted({gene for _, _, _, gene in spans}), {}, sorted(positions)
    with _open_vcf_text(overlapping) as handle:
        return (*gvcf_reads_over(handle, spans, positions), sorted(positions))


def vcf_header_contigs(path):
    """The contig IDs a (bgzipped) VCF's header declares."""
    contigs = []
    with _open_vcf_text(path) as handle:
        for line in handle:
            if not line.startswith("##"):
                break
            if line.startswith("##contig=<"):
                for field in line.strip()[len("##contig=<") :].rstrip(">").split(","):
                    key, _, value = field.partition("=")
                    if key.strip() == "ID" and value.strip():
                        contigs.append(value.strip())
    return contigs


def genes_off_reference(header_contigs, spans):
    """{gene: contig} for the genes in `spans` on an ALT contig the header does not
    declare, with or without "chr". Empty for a header that declares none: it cannot
    tell. Only ALT contigs (a "_" in the name) are judged, as only a reference without
    them is common; a header declaring some chromosomes only would otherwise put every
    gene on the rest off it."""
    if not header_contigs:
        return {}
    names = {_pypgx_contig(c) for c in header_contigs}
    return {
        gene: contig
        for contig, _, _, gene in spans
        if "_" in contig and _pypgx_contig(contig) not in names
    }


def with_header_lines(vcf_lines, extra):
    """`vcf_lines` with `extra` header lines inserted just before the #CHROM line."""
    for i, line in enumerate(vcf_lines):
        if line.startswith("#CHROM"):
            return vcf_lines[:i] + [f"{x}\n" for x in extra] + vcf_lines[i:]
    return vcf_lines


# The prefix of every header line this module and the pypgx wrapper write for each
# other. An uploaded gVCF may carry its own (a planted one, or one from another tool
# run). GATK GenotypeGVCFs copies the input's header lines into both passes' output
# (GATK 4.7.0.0), and `bcftools concat` keeps one line per key, the first file's: the
# variant pass's, the upload's (bcftools 1.24). Measured on the demo's UGT1A1 exon 1
# with such lines planted: a planted uncovered-genes line made the merge lose this
# run's (a 500), and a planted measured-genes line replaced this run's without a word.
ZAROPGX_HEADER_PREFIX = "##ZaroPGx_"


def drop_zaropgx_header_lines(job_label, vcf_gz, work_dir):
    """Remove the ##ZaroPGx_ lines from a bgzipped VCF's header, in place; how many.

    `bcftools reheader`, so the records are untouched. Nothing runs when there are none.
    In bytes, so every other header byte is kept as it was: read as text, a sample name
    that is not UTF-8 (a latin-1 one in the #CHROM line) would lose its byte.
    """
    prefix = ZAROPGX_HEADER_PREFIX.encode('ascii')
    with open(vcf_gz, 'rb') as probe:
        opener = gzip.open if probe.read(2) == b'\x1f\x8b' else open
    header = []
    with opener(vcf_gz, 'rb') as handle:
        for line in handle:
            if not line.startswith(b'#'):
                break
            header.append(line)
            if line.startswith(b'#CHROM'):
                break

    def planted(line):
        # A ##ZaroPGx_ line hidden behind a lone \r in another header line is a line
        # of its own to whatever splits on universal newlines downstream, as the
        # wrapper's readers do: the whole line goes.
        return any(piece.startswith(prefix) for piece in line.split(b'\r'))

    kept = [line for line in header if not planted(line)]
    if len(kept) == len(header):
        return 0
    header_path = os.path.join(work_dir, 'staged.header.txt')
    with open(header_path, 'wb') as fh:
        fh.writelines(kept)
    clean = os.path.join(work_dir, 'staged.reheadered.vcf.gz')
    _run_tool(
        job_label,
        ['bcftools', 'reheader', '-h', header_path, '-o', clean, vcf_gz],
        "Dropping the upload's own ZaroPGx header lines (bcftools reheader)",
    )
    os.replace(clean, vcf_gz)
    dropped = len(header) - len(kept)
    logger.warning(
        f"Job {job_label}: dropped {dropped} ZaroPGx header line(s) the upload carried"
    )
    return dropped


# The symbolic ALT allele a gVCF's reference-confidence blocks are written with, and
# the whole of what stands between a DeepVariant-class gVCF and this lane.
#
# GATK writes `<NON_REF>`; DeepVariant writes `<*>`. GenotypeGVCFs reads only the
# first, and MEASURED on a `<*>` file it does not refuse the input -- it writes rows and
# then dies partway through:
#
#   A USER ERROR has occurred: The list of input alleles must contain <NON_REF> as an
#   allele but that is not the case at position 94781859
#
# with 115 rows already in the output file. So the allele is renamed before either pass
# runs, which is a rename and nothing more: the blocks, their genotypes, their
# qualities and their depths are the caller's own, and the two are the same statement
# about the same genome in two spellings. DeepVariant's own gVCF documentation gives
# `TC,<*>` as a variant record, i.e. the symbolic allele sits beside the real one, and
# that is what makes the rename sufficient rather than merely necessary.
#
# `bcftools convert --gvcf2vcf` is NOT the alternative, measured twice: on a GATK file
# it keeps the `<NON_REF>` alleles (the note above /gvcf-to-vcf), and on a `<*>` file it
# keeps `<*>` on every row it writes -- 86,227 of them from 1,225 blocks, one per base,
# because expanding a block is its whole purpose. PharmCAT refuses both outputs.
GVCF_GATK_SYMBOLIC = b'<NON_REF>'
GVCF_OTHER_SYMBOLIC = b'<*>'
GVCF_NON_REF_DECLARATION = (
    b'##ALT=<ID=NON_REF,Description="Represents any possible alternative allele">\n'
)

# How many data records the flavour probe reads before giving up. It stops at the first
# record carrying either symbolic allele, so this bound is only reached by a file whose
# opening records carry neither -- and such a file is not one this lane can convert.
# Generous for the question: a gVCF's reference blocks are its bulk.
GVCF_FLAVOUR_PROBE_RECORDS = 200

# How many offending positions the refusal names. Three is enough to recognise the file
# and short enough to read in an error; the count says how many there were in all.
GVCF_SYMBOLIC_OFFENDERS_NAMED = 3


def normalize_gvcf_symbolic_allele(lines, write):
    """Rewrite a gVCF's `<*>` symbolic allele to GATK's `<NON_REF>`, and audit it.

    Pure over bytes: `lines` is any iterable of raw lines and `write` takes one. The
    caller owns the files, so this is testable on a list, and it works in bytes for the
    reason `drop_zaropgx_header_lines` does -- a sample name that is not UTF-8 keeps
    every byte it arrived with.

    ONLY the ALT column is touched. A `<*>` in a sample name, an INFO field or a header
    description is left exactly as it was: rewriting the line would edit data on the
    strength of a substring.

    The audit is the point of doing this as a full pass rather than a probe. Every data
    record must carry a symbolic allele, because GenotypeGVCFs genotypes every record
    and stops on the first one that does not -- after writing output. A pass that is
    already reading every line can say so BEFORE GATK starts, so the caller can refuse
    at this step instead of handing back a truncated VCF. The positions are collected,
    not raised on, so the report names the first few and counts them all.

    Returns a dict:
        renamed: records whose ALT carried `<*>`
        already_gatk: records whose ALT carried `<NON_REF>`
        without_symbolic: how many records carried neither
        offenders: up to GVCF_SYMBOLIC_OFFENDERS_NAMED "chrom:pos" strings for them
        declared: whether the `##ALT=<ID=NON_REF>` declaration had to be added
    """
    report = {
        'renamed': 0,
        'already_gatk': 0,
        'without_symbolic': 0,
        'offenders': [],
        'declared': False,
    }
    seen_declaration = False
    for line in lines:
        if line.startswith(b'##'):
            if line.startswith(b'##ALT=<ID=NON_REF'):
                seen_declaration = True
            write(line)
            continue
        if line.startswith(b'#'):
            # The #CHROM line: the last chance to declare the allele the records below
            # are about to use. Added only when the file does not already declare it,
            # so a GATK file passing through is byte-for-byte unchanged.
            if not seen_declaration:
                write(GVCF_NON_REF_DECLARATION)
                report['declared'] = True
                seen_declaration = True
            write(line)
            continue

        fields = line.split(b'\t')
        if len(fields) < 5:
            # Not a record this can read. Passed through untouched and counted as
            # carrying no symbolic allele, which is the fail-closed direction: a file
            # with rows GenotypeGVCFs will read and this cannot is a file to refuse.
            report['without_symbolic'] += 1
            write(line)
            continue
        alt = fields[4]
        if GVCF_OTHER_SYMBOLIC in alt:
            fields[4] = alt.replace(GVCF_OTHER_SYMBOLIC, GVCF_GATK_SYMBOLIC)
            report['renamed'] += 1
            write(b'\t'.join(fields))
            continue
        if GVCF_GATK_SYMBOLIC in alt:
            report['already_gatk'] += 1
            write(line)
            continue
        report['without_symbolic'] += 1
        if len(report['offenders']) < GVCF_SYMBOLIC_OFFENDERS_NAMED:
            chrom = fields[0].decode('utf-8', 'replace')
            pos = fields[1].decode('utf-8', 'replace')
            report['offenders'].append(f"{chrom}:{pos}")
        write(line)
    return report


def gvcf_symbolic_flavour(path, limit=GVCF_FLAVOUR_PROBE_RECORDS):
    """Which symbolic allele this gVCF's records use: the bytes of one, or None.

    Bounded, and keyed on the records rather than on the header for the reason
    app/api/utils/file_processor.py's `_gvcf_symbolic_allele` is: GenotypeGVCFs carries
    an `##ALT=<ID=NON_REF>` DECLARATION through into its plain-VCF output while
    stripping the blocks, so the declaration is evidence of nothing. DeepVariant writes
    no `##GVCFBlock` record at all, so the records are the only evidence there is.

    None means "neither allele was found in the window", which the caller treats as
    "nothing to normalize" -- the GATK file's path, and the honest one: a file whose
    records carry no symbolic allele is not a gVCF this lane can genotype, and
    GenotypeGVCFs will say so itself.
    """
    records = 0
    with open(path, 'rb') as probe:
        opener = gzip.open if probe.read(2) == b'\x1f\x8b' else open
    with opener(path, 'rb') as handle:
        for line in handle:
            if line.startswith(b'#'):
                continue
            fields = line.split(b'\t', 5)
            if len(fields) >= 5:
                alt = fields[4]
                if GVCF_GATK_SYMBOLIC in alt:
                    return GVCF_GATK_SYMBOLIC
                if GVCF_OTHER_SYMBOLIC in alt:
                    return GVCF_OTHER_SYMBOLIC
            records += 1
            if records >= limit:
                break
    return None


def normalize_staged_gvcf(job_label, staged, work_dir):
    """Rename a staged gVCF's `<*>` blocks to `<NON_REF>` in place; what was done.

    Nothing runs for a GATK-flavoured file: `gvcf_symbolic_flavour` stops at its first
    record, and the staged file is left byte-for-byte as it was. That matters because
    this is a full streaming decompress-and-recompress of the upload, and on a
    whole-genome gVCF that is minutes -- a cost only a file that cannot be genotyped
    without it should pay.

    Raises HTTPException(422) when the file carries records with no symbolic allele at
    all. That is the whole reason this runs as a pass rather than a probe: GenotypeGVCFs
    stops on such a record AFTER writing rows, so refusing here is the difference
    between an error at the step that caused it and a truncated VCF handed downstream.

    Peak disk is 2x the staged upload for the duration of the pass -- the renamed copy
    is written beside the original and `os.replace`s it -- and the renamed file is
    bgzipped as it is written rather than staged as text, because an uncompressed
    whole-genome gVCF is tens of gigabytes. The endpoint's `finally` removes the whole
    work_dir on every path, the refusal included, so neither copy outlives the request.

    Returns the report dict from `normalize_gvcf_symbolic_allele`, plus
    `flavour` (the allele the upload used, as text), or None when nothing was done.
    """
    flavour = gvcf_symbolic_flavour(staged)
    if flavour != GVCF_OTHER_SYMBOLIC:
        return None

    normalized = os.path.join(work_dir, 'staged.non_ref.vcf.gz')
    with open(staged, 'rb') as probe:
        opener = gzip.open if probe.read(2) == b'\x1f\x8b' else open
    with open(normalized, 'wb') as sink:
        compress = subprocess.Popen(
            ['bgzip', '-c'], stdin=subprocess.PIPE, stdout=sink
        )
        try:
            with opener(staged, 'rb') as handle:
                report = normalize_gvcf_symbolic_allele(handle, compress.stdin.write)
        finally:
            compress.stdin.close()
            code = compress.wait()
    if code != 0:
        raise HTTPException(
            status_code=500,
            detail=(
                f"bgzip exited {code} while rewriting the gVCF's reference-confidence "
                "allele; refusing to genotype a file that was not written whole."
            ),
        )

    if report['without_symbolic']:
        named = ', '.join(report['offenders'])
        count = report['without_symbolic']
        # "1 of its records carry" reads as a typo in an error someone is trying to
        # act on, and this count is 1 in the most likely case of all: one variant
        # record written without the symbolic allele.
        carry = 'record carries' if count == 1 else 'records carry'
        raise HTTPException(
            status_code=422,
            detail=(
                f"This gVCF writes its reference blocks with the "
                f"{GVCF_OTHER_SYMBOLIC.decode()} allele, which ZaroPGx renames to "
                f"GATK's {GVCF_GATK_SYMBOLIC.decode()} so GenotypeGVCFs can read them "
                f"-- but {count:,} of its {carry} no "
                f"symbolic allele at all (first: {named}). GenotypeGVCFs genotypes "
                "every record and stops on one of those with 'The list of input "
                "alleles must contain NON_REF as an allele', partway through, having "
                "already written part of the output. Renaming cannot add an allele "
                "that is not there -- the genotype likelihoods for it do not exist in "
                "the file and inventing them would be inventing data. Genotype this "
                "file with your caller's own tool and upload the plain VCF, or upload "
                "the BAM, CRAM or SAM it was called from."
            ),
        )

    os.replace(normalized, staged)
    logger.info(
        f"Job {job_label}: renamed {report['renamed']:,} "
        f"{GVCF_OTHER_SYMBOLIC.decode()} reference-confidence allele(s) to "
        f"{GVCF_GATK_SYMBOLIC.decode()} so GenotypeGVCFs can read the file"
    )
    report['flavour'] = GVCF_OTHER_SYMBOLIC.decode()
    return report


def vcf_header_has(path, line):
    """True when the (bgzipped) VCF's header holds this exact line."""
    with _open_vcf_text(path) as handle:
        for text in handle:
            if not text.startswith("##"):
                return False
            if text.rstrip("\n") == line:
                return True
    return False


def judge_pgx_pass(pgx_vcf_text_lines, positions_path, contested=()):
    """PharmCAT's positions in the PGx pass, as PharmCAT can read them, honestly.

    Each row is judged by _gvcf_row_status. Then, at every PharmCAT position:

    * every row a confident variant (or variant and reference), and no record starting
      upstream covering the position: left as GATK wrote it.
    * every row reference, every base of PharmCAT's record there (a deletion's REF spans
      several) reference too, and none of it inside a `contested` span (a gVCF record
      with another allele, which may start upstream; see contested_spans): written with
      PharmCAT's own record and alleles. GenotypeGVCFs writes a reference call at an
      indel position as `REF=<anchor base> ALT=.`, which PharmCAT discards ("not a
      valid GT format for INDELs"), so the position read as missing and every allele
      defined there became uncallable -- measured 2026-09-27 on a panel gVCF: UGT1A1
      *28/*36/*37, DPYD *3/*7 and NUDT15 *3/*6/*9, all covered and all reference.
    * anything else -- an uncertain row, a row without a genotype beside a called one, a
      `*` allele, a base of the record that is not confidently reference -- is a
      no-call. A no-call is what PharmCAT should see where the gVCF is not sure; review
      found a QUAL 15.6 het at CYP4F2 rs4020346 coming out as reference, and
      reference-block rows with 6 reads.
    * a position with no genotype at all is a no-call too; it counts as covered-but-
      not-called when GATK saw reads there (`./.:11:0`), and as absent otherwise.

    Every no-call at a PharmCAT position is written as PharmCAT's own record(s) with
    `./.` rather than GATK's row: PharmCAT reads that as missing, but beside a `*`
    allele (called or `./.`) its preprocessor adds its own 0/0 and reports reference.

    A row at a position PharmCAT does not list (the other bases of a multi-base record)
    is left as is, unless it carries a non-reference allele the lane cannot stand
    behind -- at threshold 0 such a row would otherwise reach PyPGx as a call -- or it
    is a 0/0 inside a contested span, which is GATK's forced row within a called
    deletion.

    Every row written without a finite QUAL gets `.`: GATK writes `inf` on a forced
    spanning-deletion row, and PharmCAT stops on it ("QUAL 'inf' is not a number").

    Two sets of lines come back, because two readers need different things at one kind
    of position. PharmCAT's lines are the above. The general lines -- what PyPGx and the
    mtDNA sidecar read -- are the same, except where a position holds only confident
    calls and is a no-call for PharmCAT's sake alone (a `*` allele, or a deletion
    starting upstream): there they keep GATK's rows, so a confident allele is not lost.
    Review measured one lost: the G of `C *,G 1/2` under an upstream deletion. That
    matters most for CYP2D6, whose 157 PharmCAT positions are genotyped here and whose
    call comes from PyPGx.

    Takes and returns lists of lines, so it stays a pure function of text. Returns
    (PharmCAT lines, general lines, positions rewritten, positions covered but left as
    no-calls).
    """
    known = {}
    with _open_vcf_text(positions_path) as handle:
        for line in handle:
            if not line.strip() or line.startswith('#'):
                continue
            f = line.rstrip('\n').split('\t')
            if len(f) >= 5:
                known.setdefault((f[0], f[1]), []).append((f[2], f[3], f[4]))

    header, body = [], []
    for line in pgx_vcf_text_lines:
        (header if line.startswith('#') else body).append(line.rstrip('\n'))

    # Every row's verdict, and per base the verdict of every row whose REF covers it:
    # a multi-base PharmCAT record is reference only where all of its bases are.
    by_key, base_status = {}, {}
    for line in body:
        f = line.split('\t')
        by_key.setdefault((f[0], f[1]), []).append(f)
        pos = _as_int(f[1]) if len(f) >= 10 else None
        if pos is None:
            continue
        status = _gvcf_row_status(f)
        for base in range(pos, pos + max(1, len(f[3]))):
            before = base_status.get((f[0], base))
            base_status[(f[0], base)] = status if before in (None, status) else 'uncertain'

    def fmt_value(fields, key):
        keys = fields[8].split(':')
        values = fields[9].split(':')
        return values[keys.index(key)] if key in keys and keys.index(key) < len(values) else None

    def finite_qual(fields):
        if len(fields) <= 5 or fields[5] == '.':
            return fields
        qual = _as_float(fields[5])
        if qual is not None and qual == qual and abs(qual) != float('inf'):
            return fields
        return fields[:5] + ['.'] + fields[6:]

    def no_call(fields):
        sample = fields[9].split(':')
        sample[0] = './.'
        return fields[:5] + ['.'] + fields[6:9] + [':'.join(sample)]

    def has_nonref(fields):
        gt = fields[9].split(':', 1)[0].replace('|', '/').split('/')
        return any(a not in ('0', '.', '') for a in gt)

    def contests(span, chrom, start, end, single_base):
        c, s, e, insertion_only = span
        return c == chrom and s <= end and e >= start and not (single_base and insertion_only)

    rewritten, demoted, out, general, done = 0, 0, [], [], set()
    for line in body:
        f = line.split('\t')
        key = (f[0], f[1])
        if key in done:
            continue
        done.add(key)
        rows = by_key[key]
        pharmcat = known.get(key)
        statuses = [_gvcf_row_status(r) for r in rows]

        if not pharmcat:
            for r, status in zip(rows, statuses):
                weak_call = len(r) >= 10 and status == 'uncertain' and has_nonref(r)
                inside = (
                    len(r) >= 10
                    and status != 'missing'
                    and not has_nonref(r)
                    and any(contests(sp, r[0], int(r[1]), int(r[1]), True) for sp in contested)
                )
                row = '\t'.join(no_call(r) if weak_call or inside else finite_qual(r))
                out.append(row)
                general.append(row)
            continue

        pos = int(f[1])
        end = pos + max(len(ref) for _, ref, _ in pharmcat) - 1
        snv = all(len(ref) == 1 and all(len(a) == 1 for a in alt.split(',')) for _, ref, alt in pharmcat)
        dp = next(
            (d for d in (fmt_value(r, 'DP') for r in rows if len(r) >= 10) if d not in (None, '', '.')),
            None,
        )

        def pharmcat_record(genotype):
            fmt, sample = ('GT:DP', f'{genotype}:{dp}') if dp else ('GT', genotype)
            return [
                '\t'.join([f[0], f[1], rid, ref, alt, '.', '.', '.', fmt, sample])
                for rid, ref, alt in pharmcat
            ]

        # The general file keeps its no-calls, so the published VCF says what the gVCF
        # said. PyPGx never reads them as such: Beagle would fill them in, so /genotype
        # drops no-calls first and counts them in the call's note (pypgx_wrapper's
        # drop_no_calls).
        def emit(pharmcat_rows, general_rows=None):
            out.extend(pharmcat_rows)
            general.extend(pharmcat_rows if general_rows is None else general_rows)

        # A no-call at a PharmCAT position is written as PharmCAT's own record with
        # `./.`, never with GATK's alleles: beside a `*` allele PharmCAT's preprocessor
        # adds a 0/0 record of its own and reports reference (review: rs17376848 A/A
        # under a het GGAA>G anchored upstream, whether the `*` row was called or ./.).
        # For the same reason a `*` row is never taken as a call.
        star = any('*' in r[4].split(',') for r in rows if len(r) >= 5)
        # A variant row that a record starting upstream covers is not what it looks
        # like: GATK drops the `*` of `C *,G 1/2` and writes `C G 0/1` with AD 0,15.
        upstream = any(
            contests(sp, f[0], pos, pos, snv) and sp[1] < pos for sp in contested
        )
        confident = 'variant' in statuses and all(
            s in ('variant', 'reference') for s in statuses
        )
        gatk_rows = ['\t'.join(finite_qual(r)) for r in rows]

        if all(s == 'missing' for s in statuses):
            emit(pharmcat_record('./.'))
            if (_as_int(dp) or 0) > 0:
                demoted += 1
            continue
        if confident and (star or upstream):
            emit(pharmcat_record('./.'), gatk_rows)
            demoted += 1
            continue
        if star or any(s in ('uncertain', 'missing') for s in statuses):
            emit(pharmcat_record('./.'))
            demoted += 1
            continue
        if 'variant' in statuses:
            emit(gatk_rows)
            continue

        if any(contests(sp, f[0], pos, end, snv) for sp in contested) or any(
            base_status.get((f[0], b)) != 'reference' for b in range(pos, end + 1)
        ):
            emit(pharmcat_record('./.'))
            demoted += 1
            continue
        if {(r[3], r[4]) for r in rows} == {(ref, alt) for _, ref, alt in pharmcat}:
            emit(gatk_rows)
            continue
        emit(pharmcat_record('0/0'))
        rewritten += 1

    head = [h + '\n' for h in header]
    return (
        head + [o + '\n' for o in out],
        head + [g + '\n' for g in general],
        rewritten,
        demoted,
    )


def rewrite_homref_to_pharmcat_alleles(pgx_vcf_text_lines, positions_path, contested=()):
    """judge_pgx_pass's PharmCAT lines alone: (lines, rewritten, left as no-calls)."""
    lines, _, rewritten, demoted = judge_pgx_pass(
        pgx_vcf_text_lines, positions_path, contested
    )
    return lines, rewritten, demoted


def _run_tool(job_label, argv, what, status_code=500):
    """Run a conversion subprocess, raising HTTPException on anything but exit 0.

    One helper for the five subprocess calls the gVCF conversion makes, rather than
    five copies of the same eight lines: the failure text is the only thing that
    differs, and five copies of it would drift the way the two copies of the gVCF
    refusal copy did.
    """
    logger.info(f"Job {job_label}: running {' '.join(argv)}")
    try:
        result = subprocess.run(argv, capture_output=True, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        message = f"{argv[0]} could not be executed - check container configuration ({exc})"
        logger.error(f"Job {job_label}: {message}")
        raise HTTPException(status_code=500, detail=message)

    stderr = (result.stderr or b'').decode('utf-8', errors='replace').strip()
    if result.returncode != 0:
        message = f"{what} failed with exit code {result.returncode}: {stderr}"
        logger.error(f"Job {job_label}: {message}")
        raise HTTPException(status_code=status_code, detail=message)
    if stderr:
        logger.warning(f"Job {job_label}: {argv[0]} stderr: {stderr}")
    return stderr


def convert_gvcf_to_vcf(
    job_label,
    input_path,
    work_dir,
    output_vcf,
    reference_path,
    positions_path,
    source_build=None,
):
    """Genotype a gVCF into a plain VCF, index it, and vouch for the result.

    Blocking -- call it through asyncio.to_thread under _to_thread_semaphore, exactly
    like the BCF/CRAM/SAM conversions and the liftover: two GenotypeGVCFs passes over
    a whole-genome gVCF run for minutes and a blocking subprocess on the event loop
    would take /health (and with it the container healthcheck) down with it.

    Every failure path raises HTTPException, so a caller that returns normally can
    promise `output_vcf` exists, is BGZF-framed and holds at least one record. An
    empty-but-valid VCF is a 422 for the same reason it is in convert_bcf_to_vcf():
    downstream it reads as "no variants found", which is a clinical statement rather
    than the truncated-or-wrong-input it actually is.

    Four steps:

    1. Stage the upload as a bgzipped, tabix-indexed `.vcf.gz`. GenotypeGVCFs needs an
       index and needs a filename extension it recognises, and the stored upload name
       is guaranteed to be NEITHER: safe_upload_name() has no `.gvcf` in
       SAFE_UPLOAD_EXTENSIONS, so `sample.gvcf` reaches disk with no extension at all,
       and a `.g.vcf.gz` upload can be plain gzip rather than BGZF. `bcftools view -Oz`
       unconditionally, rather than renaming when the bytes already look bgzipped,
       because it is the one path that is correct for plain text, plain gzip, BGZF
       *and* BCF -- which is what lets a gVCF that was written as a BCF use this lane
       instead of needing one of its own.
    2. The PGx pass: every position in PharmCAT's list, variant or confidently
       reference. This is what makes the conversion worth doing. Judged by
       judge_pgx_pass into PharmCAT's own file (`<output>.pharmcat.vcf.gz`, returned as
       pharmcat_vcf_path) and the rows the merged output carries. The merged output's
       header also says which PyPGx genes, and which of the other genes' positions, the
       gVCF has no reads over, and which genes' positions were measured (gvcf_coverage),
       the one thing its reference blocks tell PyPGx.
    3. The variant pass: everything OUTSIDE that list, variants only -- for PyPGx
       (which reads the whole call set, not just PharmCAT's positions) and for the
       mtDNA sidecar (pharmcat_positions.vcf carries no chrM at all; see
       app/mtdna/mt_rnr1.py).
    4. `bcftools concat -a -D` of the two. `-a` handles the interleaved positions.
       `-D` is NOT belt and braces: the two passes are complements by INTERVAL, and
       GATK selects records for a VariantWalker by OVERLAP, so a record that starts
       outside a PharmCAT interval and extends into it satisfies both `-L` and `-XL`
       and is emitted twice. That is not hypothetical at these loci -- the interval
       list's multi-base-REF indel anchors are exactly where a spanning record lands --
       and `concat -a` alone keeps both copies, so a duplicate would reach PyPGx and
       PharmCAT. `-D` drops the second copy of an identical record. And before the
       concat the variant pass loses every record at a position the PGx pass wrote a
       row for (step 3b): measured with GATK 4.7.0.0, a record starting at a PharmCAT
       position and running past its interval comes out of both passes, and `-D` kept
       the variant pass's `1/1 GQ 15` over the PGx pass's no-call.

    Returns:
        dict of paths and honest counts, for the response and the JobStep output_data.
    """
    staged = os.path.join(work_dir, 'staged.vcf.gz')
    pgx_vcf = os.path.join(work_dir, 'pgx_positions.vcf.gz')
    variant_vcf = os.path.join(work_dir, 'variants.vcf.gz')

    # 1. Stage.
    _run_tool(
        job_label,
        ['bcftools', 'view', '-O', 'z', '-o', staged, input_path],
        'Re-encoding the uploaded gVCF as a bgzipped VCF (bcftools view)',
    )
    if not os.path.exists(staged) or os.path.getsize(staged) == 0:
        raise HTTPException(
            status_code=500,
            detail=(
                "bcftools view exited 0 but wrote no bgzipped copy of the uploaded "
                "gVCF; refusing to genotype a file that is not there."
            ),
        )
    # The upload's own ##ZaroPGx_ lines go before either pass reads it (see
    # ZAROPGX_HEADER_PREFIX): the coverage lines in the output are this run's alone.
    drop_zaropgx_header_lines(job_label, staged, work_dir)
    # 1b. The reference-confidence allele, in the spelling GenotypeGVCFs reads. Nothing
    # runs for a GATK file; a DeepVariant-class one is renamed here, and audited in the
    # same pass, rather than dying partway through the PGx pass with rows already
    # written. Before the index, because it rewrites the file. See normalize_staged_gvcf.
    symbolic = normalize_staged_gvcf(job_label, staged, work_dir)
    _run_tool(
        job_label,
        ['bcftools', 'index', '-t', '-f', staged],
        'Indexing the uploaded gVCF (bcftools index)',
    )

    # 1c. A GRCh37 gVCF is genotyped against GRCh37 coordinates, so every interval list
    # and every position comparison below has to be in the file's own build. PharmCAT's
    # list is GRCh38-only, so it is expressed in GRCh37 once and cached
    # (derive_grch37_positions). Genotyping a GRCh37 file at GRCh38 positions selects the
    # wrong loci SILENTLY -- GATK checks an interval list against the reference
    # dictionary, not against biology -- which is why this lane was refused until the
    # list could be lifted.
    #
    # The output of the PGx pass is therefore in GRCh37 too, and PharmCAT is GRCh38-only.
    # Three outputs leave this function with three different coordinate needs:
    #   * the merged VCF stays GRCh37 and main.nf's existing LiftoverVCF step lifts it,
    #     with the reject accounting that step already does;
    #   * the PharmCAT sidecar is lifted HERE, because nothing downstream lifts it;
    #   * the mtDNA sidecar keeps reading the unlifted merged VCF, which is what avoids
    #     pushing chrM through an hg19-sourced chain (see main.nf's own comment: it
    #     shifts MT-RNR1 by 2 and would report a pathogenic m.1555A>G at 1553).
    lifted_to_grch37 = _is_grch37(source_build)
    # The GRCh38 list is kept under its own name because the HONEST COUNTS at the end of
    # this function intersect PharmCAT's positions with the sidecar, and the sidecar is
    # GRCh38 whatever the input was. Comparing the GRCh37 list against it matches nothing
    # -- measured: every GRCh37 gVCF reported "0 of 1,226 positions covered" while the
    # pass had in fact called 1,225 of them.
    grch38_positions_path = positions_path
    if lifted_to_grch37:
        positions_path = derive_grch37_positions(job_label, positions_path, work_dir)

    # 2. The PGx pass.
    _run_tool(
        job_label,
        build_genotype_gvcfs_argv(
            reference_path,
            staged,
            pgx_vcf,
            intervals=positions_path,
            include_non_variant=True,
            min_confidence=0,
        ),
        'Genotyping the gVCF at PharmCAT positions (GATK GenotypeGVCFs)',
    )

    # 2b. Honest calls at PharmCAT's positions, in PharmCAT's allele representation.
    # See judge_pgx_pass: without the representation, every covered-and-reference indel
    # position is discarded by PharmCAT and reads as missing; without the gVCF's own
    # records (gvcf_contested_spans), a position inside a deletion called upstream of it
    # is written reference. PharmCAT gets its own file of these positions alone, beside
    # the output -- the alignment lanes' shape (PyPGxBam2Vcf's pharmcat_vcf) -- and the
    # general file keeps GATK's rows where a confident call is a no-call only for
    # PharmCAT's sake.
    contested = gvcf_contested_spans(job_label, staged, positions_path, work_dir)
    with _open_vcf_text(pgx_vcf) as handle:
        fixed_lines, general_lines, n_homref_rewritten, n_positions_uncertain = (
            judge_pgx_pass(handle.readlines(), positions_path, contested)
        )
    fixed_text = os.path.join(work_dir, 'pgx_positions.pharmcat_alleles.vcf')
    with open(fixed_text, 'w', encoding='utf-8') as fh:
        fh.writelines(fixed_lines)
    pharmcat_vcf = output_vcf[: -len('.vcf.gz')] + '.pharmcat.vcf.gz'
    if lifted_to_grch37:
        # The one output this function has to lift itself: PharmCAT is GRCh38-only and
        # nothing downstream touches this file (main.nf's LiftoverVCF takes the merged
        # VCF, not the sidecar). Through the same run_liftover_pipeline the /liftover-vcf
        # endpoint uses, so the reject-rate guard and the vouching are the ones already
        # trusted for a GRCh37 VCF upload -- and its MT special-casing is inert here,
        # because PharmCAT's position list carries no chrM at all.
        #
        # MEASURED: all 1,226 positions lift back to the exact GRCh38 coordinate they
        # came from, so a reject here means something changed rather than that some
        # positions are expected to fall out.
        grch38_text = os.path.join(work_dir, 'pgx_positions.grch38.vcf')
        rejected = os.path.join(work_dir, 'pgx_positions.grch38.rejected.vcf')
        chain = LIFTOVER_CHAIN_PATHS[('GRCh37', 'GRCh38')]
        mismatch = pinned_mismatch(chain, CHAIN_SHA256, "The liftover chain")
        if mismatch:
            raise HTTPException(status_code=500, detail=mismatch)
        before = count_vcf_records(fixed_text)
        # Picard directly, with an explicit heap, rather than through
        # run_liftover_pipeline. Two reasons, both about this file specifically:
        #
        # * MEMORY. That helper passes no --java-options, so GATK sizes its own heap from
        #   the container -- fine for /liftover-vcf, which runs the lift alone, but this
        #   runs straight after two GenotypeGVCFs passes in the same container and was
        #   OOM-killed when measured. The heap is set explicitly instead, and it is sized
        #   by the REFERENCE rather than by the record count: 2g dies with
        #   "java.lang.OutOfMemoryError: Java heap space" on these same 1,226 records,
        #   because Picard holds the GRCh38 sequence it checks each lifted REF against.
        #   GRCH37_POSITIONS_HEAP is the measured figure for exactly this file (4g; 3g
        #   OOMs), so the two lifts of it share one constant.
        # * A BETTER GUARD IS AVAILABLE. The helper's reject-RATE guard suits an unknown
        #   upload. This file is PharmCAT's own position list and every one of its 1,226
        #   positions is measured to round-trip, so the honest check is an exact count:
        #   anything less means the chain or the list changed, not that some positions
        #   were expected to fall out. The helper's contig renaming and MT special-casing
        #   are both inert here anyway -- this file is chr-named and carries no chrM.
        _run_tool(
            job_label,
            [
                'gatk', '--java-options', f'-Xmx{GRCH37_POSITIONS_HEAP}',
                'LiftoverVcf',
                '-I', fixed_text,
                '-O', grch38_text,
                '--CHAIN', chain,
                '-R', REFERENCE_PATHS['hg38'],
                '--REJECT', rejected,
                '--WARN_ON_MISSING_CONTIG', 'true',
                '--RECOVER_SWAPPED_REF_ALT', 'true',
            ],
            "Lifting PharmCAT's positions back to GRCh38 (Picard LiftoverVcf)",
        )
        after = count_vcf_records(grch38_text)
        if after != before:
            dropped = count_vcf_records(rejected) if os.path.exists(rejected) else None
            raise HTTPException(
                status_code=500,
                detail=(
                    f"Lifting PharmCAT's positions back to GRCh38 kept {after} of "
                    f"{before}"
                    + (f" ({dropped} rejected)" if dropped is not None else "")
                    + ". PharmCAT would then be handed a partial position list and every "
                    "dropped position would read as a no-call with nothing in the output "
                    "to explain it. All 1,226 round-tripped when measured, so a "
                    "shortfall means the chain or the position list has changed."
                ),
            )
        fixed_text = grch38_text
    _run_tool(
        job_label,
        ['bcftools', 'view', '-O', 'z', '-o', pharmcat_vcf, fixed_text],
        "Writing PharmCAT's calls at its positions (bcftools view)",
    )
    _run_tool(
        job_label,
        ['bcftools', 'index', '-t', '-f', pharmcat_vcf],
        'Indexing the PharmCAT-position calls (bcftools index)',
    )
    # 2c. The PyPGx genes the gVCF has no reads over, from its own records (see
    # UNCOVERED_GENES_HEADER_KEY), in the header of the file the merge starts from.
    # `bcftools concat` carries a header line of either input into its output
    # (measured, bcftools 1.24); the output is checked for it below.
    if lifted_to_grch37:
        # NOT measured, and said so rather than measured wrongly. gvcf_coverage reads
        # PyPGx's gene regions in GRCh38 (pypgx_gene_spans_grch38), which select the
        # wrong loci on a GRCh37 file -- CYP2D6's GRCh38 window sits roughly 400 kb from
        # its GRCh37 one. Lifting PyPGx's tables too would be a second derived coordinate
        # set to keep right, so this lane emits the "never measured" form instead: the
        # wrapper then reads these genes as an uploaded VCF's and checks them for
        # genotypes (position_evidence), which is correct and already tested. The cost is
        # that a GRCh37 gVCF's reference blocks do not vouch for PyPGx's coverage; the
        # PharmCAT half of the lane, which is the half worth having, is unaffected.
        uncovered, without_reads, measured = [], {}, []
        logger.info(
            f"Job {job_label}: PyPGx coverage not measured for a GRCh37 gVCF "
            "(its gene regions are GRCh38); the genes are read as an uploaded VCF's"
        )
    else:
        uncovered, without_reads, measured = gvcf_coverage(
            job_label,
            staged,
            pypgx_gene_table_path(),
            pypgx_allele_table_path(),
            work_dir,
        )
    uncovered_line = f"##{UNCOVERED_GENES_HEADER_KEY}={','.join(uncovered) or '.'}"
    unread = ",".join(
        f"{g}:{';'.join(str(p) for p in sorted(ps))}"
        for g, ps in sorted(without_reads.items())
    )
    off_reference = genes_off_reference(
        vcf_header_contigs(staged), pypgx_gene_spans_grch38(pypgx_gene_table_path())
    )
    listed = ",".join(f"{g}:{c}" for g, c in sorted(off_reference.items()))
    coverage_lines = [
        uncovered_line,
        f"##{COVERAGE_MEASURED_ON_HEADER_KEY}=gVCF",
        f"##{OFF_REFERENCE_HEADER_KEY}={listed or '.'}",
        f"##{POSITIONS_WITHOUT_READS_HEADER_KEY}={unread or '.'}",
        f"##{POSITIONS_MEASURED_HEADER_KEY}={','.join(measured) or '.'}",
    ]
    general_lines = with_header_lines(general_lines, coverage_lines)
    logger.info(
        f"Job {job_label}: {len(uncovered)} PyPGx gene(s) with no reads in the gVCF"
        + (f": {', '.join(uncovered)}" if uncovered else "")
        + f"; positions with none in {len(without_reads)} more"
    )
    general_text = os.path.join(work_dir, 'pgx_positions.general.vcf')
    with open(general_text, 'w', encoding='utf-8') as fh:
        fh.writelines(general_lines)
    general_vcf = os.path.join(work_dir, 'pgx_positions.general.vcf.gz')
    _run_tool(
        job_label,
        ['bcftools', 'view', '-O', 'z', '-o', general_vcf, general_text],
        'Writing the calls at PharmCAT positions for the other readers (bcftools view)',
    )
    _run_tool(
        job_label,
        ['bcftools', 'index', '-t', '-f', general_vcf],
        'Indexing the calls at PharmCAT positions (bcftools index)',
    )
    logger.info(
        f"Job {job_label}: {n_homref_rewritten} reference position(s) rewritten "
        f"with PharmCAT's own alleles; {n_positions_uncertain} not called with "
        "confidence, left as no-calls"
    )

    # 3. The variant pass.
    _run_tool(
        job_label,
        build_genotype_gvcfs_argv(
            reference_path,
            staged,
            variant_vcf,
            exclude_intervals=positions_path,
        ),
        'Genotyping the remaining variants (GATK GenotypeGVCFs)',
    )

    # 3b. The PGx pass has the last word at every position it wrote a row for. A record
    # that starts at a PharmCAT position and runs past its interval is emitted by BOTH
    # passes (measured with GATK 4.7.0.0: TCAA>T 1/1 GQ 15 at a PharmCAT SNV), and
    # `concat -D` keeps the variant pass's copy -- undoing the no-call. So the variant
    # pass loses every record at those positions first.
    #
    # A gVCF with no record at any PharmCAT position (one over chrM alone, say) leaves
    # the PGx pass no row, and so nothing to drop. bcftools 1.24 refuses an empty
    # targets file ("Failed to read the targets: ^<file>", exit 255), which turned that
    # gVCF into a 500; the variant pass is then taken whole, and no targets file is
    # written. Its PharmCAT positions are all no-calls, and the counts below say so (0
    # of PharmCAT's positions carried a call).
    rows = [
        f"{f[0]}\t{f[1]}\n"
        for f in (line.split('\t', 2) for line in general_lines)
        if not f[0].startswith('#') and len(f) > 2
    ]
    if rows:
        pgx_rows = os.path.join(work_dir, 'pgx_positions.rows.tsv')
        with open(pgx_rows, 'w', encoding='utf-8') as fh:
            fh.writelines(rows)
        outside = os.path.join(work_dir, 'variants.outside_pgx.vcf.gz')
        _run_tool(
            job_label,
            [
                'bcftools', 'view', '-T', f'^{pgx_rows}',
                '-O', 'z', '-o', outside, variant_vcf,
            ],
            'Dropping variant-pass records the PGx pass decides (bcftools view)',
        )
    else:
        logger.warning(
            f"Job {job_label}: the gVCF has no record at any PharmCAT position; "
            "keeping the whole variant pass"
        )
        outside = variant_vcf
    # `concat -a` opens every input through its index; GATK indexes its own outputs,
    # bcftools view does not.
    _run_tool(
        job_label,
        ['bcftools', 'index', '-t', '-f', outside],
        'Indexing the variant-pass records (bcftools index)',
    )

    # 4. One file. Order matters only for readability -- `-a` sorts the union. `-D` is
    # load-bearing; see step 4 in the docstring.
    _run_tool(
        job_label,
        [
            'bcftools', 'concat', '-a', '-D',
            '-O', 'z', '-o', output_vcf, outside, general_vcf,
        ],
        'Merging the two genotyped passes (bcftools concat)',
    )

    # Vouching, in the same order and for the same reasons as convert_bcf_to_vcf().
    if not os.path.exists(output_vcf) or os.path.getsize(output_vcf) == 0:
        _discard_output(output_vcf)
        message = f"bcftools concat exited 0 but wrote no VCF to {output_vcf}"
        logger.error(f"Job {job_label}: {message}")
        raise HTTPException(status_code=500, detail=message)

    if not _looks_gzipped(output_vcf):
        _discard_output(output_vcf)
        message = (
            f"The genotyped output {output_vcf} is not compressed at all. Everything "
            "downstream opens it as bgzip, so refusing to treat this as a valid "
            "conversion."
        )
        logger.error(f"Job {job_label}: {message}")
        raise HTTPException(status_code=500, detail=message)

    if not vcf_has_records(output_vcf):
        _discard_output(output_vcf)
        message = (
            f"Genotyping produced a valid but empty VCF (no records) from "
            f"{os.path.basename(input_path)}. That is a truncated or wrong input, not "
            f"a negative result -- shipping it would read downstream as 'no variants "
            f"found'."
        )
        logger.error(f"Job {job_label}: {message}")
        raise HTTPException(status_code=422, detail=message)

    # Without the uncovered-genes line, PyPGx would take this file for a VCF with no
    # coverage evidence and leave uncalled every gene the sample matches the reference
    # over. Without the positions or measured-genes line it would fall back to trusting
    # every position of every gene it reads (the wrapper's position_evidence). So every
    # coverage line must have survived the merge.
    lost = [line for line in coverage_lines if not vcf_header_has(output_vcf, line)]
    if lost:
        _discard_output(output_vcf)
        keys = ", ".join(line[2:].split("=", 1)[0] for line in lost)
        message = (
            f"The merged VCF lost its {keys} header line(s) (bcftools concat), so "
            "PyPGx could not tell which genes and positions the gVCF had reads over."
        )
        logger.error(f"Job {job_label}: {message}")
        raise HTTPException(status_code=500, detail=message)

    # Tabix index. Best effort for the same reason as the liftover's and the BCF
    # route's: the pipeline re-indexes when no .tbi travels with the VCF.
    tbi_path = f"{output_vcf}.tbi"
    try:
        index_result = subprocess.run(
            ['bcftools', 'index', '-t', '-f', output_vcf],
            capture_output=True,
            check=False,
        )
        if index_result.returncode != 0 or not os.path.exists(tbi_path):
            index_stderr = (index_result.stderr or b'').decode('utf-8', errors='replace').strip()
            logger.warning(f"Job {job_label}: could not tabix-index {output_vcf}: {index_stderr}")
            tbi_path = None
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning(f"Job {job_label}: could not tabix-index {output_vcf}: {exc}")
        tbi_path = None

    # Honest counts. The denominator is read from the staged interval list rather than
    # hard-coded, so a PharmCAT bump that changes the list changes it in the same edit --
    # there is no second number to forget. The numerator is an INTERSECTION against that
    # same set, and counts only positions that came back with a called genotype; see
    # count_positions_with_calls for the two ways a row count gets this wrong.
    # Against the GRCh38 list, to match the GRCh38 sidecar these counts describe.
    pharmcat_positions = read_vcf_positions(grch38_positions_path)
    n_pharmcat_positions = len(pharmcat_positions)
    n_pgx_positions_called = count_positions_with_calls(pharmcat_positions, pharmcat_vcf)
    # Covered-but-uncertain positions are no-calls too, but not "not covered".
    n_positions_absent = max(
        0, n_pharmcat_positions - n_pgx_positions_called - n_positions_uncertain
    )

    size = os.path.getsize(output_vcf)
    logger.info(
        f"Job {job_label}: wrote {output_vcf} ({size} bytes); "
        f"{n_pgx_positions_called}/{n_pharmcat_positions} PharmCAT positions covered"
    )
    return {
        'vcf_path': output_vcf,
        'vcf_index': tbi_path,
        'vcf_size_bytes': size,
        'pharmcat_vcf_path': pharmcat_vcf,
        'n_pharmcat_positions': n_pharmcat_positions,
        'n_pgx_positions_called': n_pgx_positions_called,
        'n_positions_absent': n_positions_absent,
        'n_positions_uncertain': n_positions_uncertain,
        'n_homref_rewritten_to_pharmcat_alleles': n_homref_rewritten,
        # What was done to the upload before it was genotyped, so the report can say
        # it: the file GATK read is not byte-for-byte the file that was uploaded. None
        # for a GATK gVCF, which is passed through untouched.
        'symbolic_allele_renamed_from': (symbolic or {}).get('flavour'),
        'n_symbolic_alleles_renamed': (symbolic or {}).get('renamed'),
        # Whether PharmCAT's positions had to be expressed in the file's own build to
        # genotype it, so the report can say so: the positions this run emitted
        # reference calls over are not the ones PharmCAT ships, and the reader is owed
        # that. None for a GRCh38 gVCF, which uses the list as shipped.
        'positions_expressed_in': 'GRCh37' if lifted_to_grch37 else None,
    }


@app.post("/gvcf-to-vcf")
async def gvcf_to_vcf(
    file: UploadFile = File(...),
    reference_genome: str = Form("hg38"),
    # The build the UPLOAD is expressed against, as the app detected it -- not the build
    # to report on. A GRCh37 gVCF is genotyped against GRCh37 coordinates and its
    # PharmCAT sidecar is lifted to GRCh38 before it leaves; main.nf lifts the merged
    # VCF. Defaults to empty, which means GRCh38 and the behaviour from before this
    # existed, so a caller that does not send it is unaffected.
    source_build: str = Form(""),
    patient_id: Optional[str] = Form(None),
    report_id: Optional[str] = Form(None),
    job_id: Optional[str] = Form(None),
    step_name: Optional[str] = Form("gvcf_to_vcf")
):
    """
    Genotype a GATK gVCF into a plain, bgzipped, tabix-indexed GRCh38 VCF.

    Two GATK GenotypeGVCFs passes joined with `bcftools concat -a`: PharmCAT's own
    positions emitted with `--include-non-variant-sites`, and every other variant.
    The reference genotypes in the result come from the gVCF's reference-confidence
    blocks, so they are called data -- this is not `--absent-to-ref`, which fabricates
    them.

    GRCh38 only, and that is a real limit rather than a missing form field.
    `pharmcat_positions.vcf` exists in GRCh38 coordinates alone (PharmCAT is a
    GRCh38-only tool), so there is no interval list to run the PGx pass over for a
    GRCh37 gVCF: genotyping one against a GRCh38 interval list would select the wrong
    loci, and genotyping it without one would throw away the reference blocks that are
    the whole reason this endpoint exists. A GRCh37 gVCF is refused at upload
    (app/api/utils/file_processor.py) with the way out spelled out; this check is the
    server-side half of that decision, not a duplicate of it.

    The output is deliberately NOT named `*.g.vcf*`: PharmCAT condemns a gVCF by
    filename before it reads a byte, so a correct conversion under the wrong name is
    still refused at the far end of the pipeline.
    """
    job_client = None
    work_dir = None
    output_dir = None
    try:
        if job_id:
            try:
                job_client = JobClient(job_id=job_id, step_name=step_name)
                await job_client.start_step("Starting gVCF genotyping")
            except Exception as e:
                logger.warning(f"Failed to initialize workflow client: {e}")
                job_client = None

        # The target build, checked as a BUILD (hg38 and grch38 both pass) exactly as
        # /liftover-vcf checks its own. See the docstring for why there is only one.
        target_key = (reference_genome or "hg38").strip().lower()
        if REFERENCE_BUILDS.get(target_key) != 'GRCh38':
            raise HTTPException(
                status_code=400,
                detail=(
                    f"gVCF genotyping targets GRCh38 only; got "
                    f"reference_genome={reference_genome!r}. PharmCAT's position list, "
                    "which this conversion emits reference calls over, exists in GRCh38 "
                    "coordinates only. Post hg38 (or grch38), or omit the field."
                ),
            )
        reference_path = REFERENCE_PATHS[target_key]
        # A GRCh37 gVCF is GENOTYPED against GRCh37 -- GenotypeGVCFs reads the
        # reference the file's own records are expressed against, and handing it GRCh38
        # would be exactly the wrong-loci failure this lane exists to avoid.
        # `reference_genome` above stays the TARGET build (GRCh38, where the result is
        # reported); the SOURCE reference is chosen here from the build the app detected.
        # The PharmCAT sidecar is lifted to GRCh38 before it leaves this endpoint, and
        # main.nf's existing LiftoverVCF step lifts the merged VCF.
        if _is_grch37(source_build):
            reference_path = REFERENCE_PATHS['hg19']
            # No job label yet -- this runs before local_job_id is minted below, and
            # referencing it here was a NameError on every GRCh37 gVCF until flake8's
            # undefined-name gate caught it. The file's name is what identifies the
            # request at this point, as it does for the other pre-staging logging.
            logger.info(
                f"GRCh37 gVCF {file.filename!r}: genotyping against {reference_path}, "
                "with PharmCAT's positions expressed in GRCh37"
            )
        if not os.path.exists(reference_path):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"gVCF genotyping requires the GRCh38 reference FASTA, which is not "
                    f"present at {reference_path}. Fetch the reference before genotyping."
                ),
            )

        # The prerequisite that is easiest to be missing, so it gets the loudest 400.
        # This is not a file the image ships: it is staged under the /reference bind
        # mount, and a reference tree populated before genome-downloader learned about
        # it will not have it (that module short-circuits on /reference/.download_complete).
        if not os.path.exists(PHARMCAT_POSITIONS_PATH):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"PharmCAT's position list is not present at "
                    f"{PHARMCAT_POSITIONS_PATH}. It is the interval list this "
                    "conversion emits reference calls over, so there is nothing to "
                    "genotype against without it. Stage it there -- it ships inside "
                    "the pgx_pharmcat image at /pharmcat/pharmcat_positions.vcf, and "
                    "genome-downloader fetches it for the pinned PharmCAT version on a "
                    "reference tree that is not already marked complete. It must be "
                    "re-staged on every PharmCAT version bump."
                ),
            )

        # Present is not the same as usable, and the difference is reachable rather than
        # theoretical: genome-downloader's download_file() never checks the HTTP status,
        # so a 404 from the pinned release URL writes its error body to this exact path
        # and reports the entry "ready" (gz_path == fasta_path for it, so nothing
        # extracts or indexes and nothing else would notice). GATK would then fail with
        # an opaque parse error and the operator would never see the 400 above, which is
        # the one message that names the file and the fix. Vouching for content here is
        # the same rule the conversion's own output is held to.
        if not read_vcf_positions(PHARMCAT_POSITIONS_PATH, limit=1):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"PharmCAT's position list at {PHARMCAT_POSITIONS_PATH} carries no "
                    "variant records, so it is not a usable interval list -- most "
                    "likely a failed download left an error document at that path "
                    "(genome-downloader does not check the HTTP status). Re-stage it: "
                    "it ships inside the pgx_pharmcat image at "
                    "/pharmcat/pharmcat_positions.vcf. It must be re-staged on every "
                    "PharmCAT version bump."
                ),
            )
        # Usable is not the same as right: checked against its pin, cached per file
        # identity, so this reads the 64 KB file once per process and copy.
        if PHARMCAT_POSITIONS_PIN:
            mismatch = await asyncio.to_thread(
                pinned_mismatch,
                PHARMCAT_POSITIONS_PATH,
                PHARMCAT_POSITIONS_PIN,
                "PharmCAT's position list",
            )
            if mismatch:
                raise HTTPException(status_code=400, detail=mismatch)

        # Sanitised for the same reason as every other route here: file.filename is
        # attacker-controlled and this name reaches subprocess argv and the shared
        # volume. See safe_upload_name's docstring.
        local_job_id = str(uuid.uuid4())
        work_dir = tempfile.mkdtemp(dir=TEMP_DIR)
        filename = safe_upload_name(file.filename or "input.g.vcf.gz", local_job_id)
        input_path = os.path.join(work_dir, filename)
        # Output goes on the shared volume, not this container's /tmp -- the caller is
        # a Nextflow process in another container. See conversion_output_dir().
        output_dir = conversion_output_dir(local_job_id, job_id, patient_id)
        # `.genotyped.vcf.gz`, and stored_stem() rather than splitext, so the name says
        # what happened and a misdirected `.vcf.gz` post cannot yield `<name>.vcf.vcf.gz`.
        output_vcf = os.path.join(
            output_dir, f"{stored_stem(filename)}.genotyped.vcf.gz"
        )
        # Belt and braces on the name rule. safe_upload_name() strips the dots out of
        # the stem, so `sample.g.vcf.gz` is already stored as `sampleg_<uuid>.vcf.gz`
        # and this can only fire if that sanitiser changes -- which is exactly when it
        # needs to, because the symptom otherwise is a PharmCAT refusal swallowed by
        # main.nf's `|| true` at the other end of the run.
        if PHARMCAT_GVCF_NAME_RE.search(os.path.basename(output_vcf)):
            raise HTTPException(
                status_code=500,
                detail=(
                    f"Refusing to publish the genotyped VCF as "
                    f"{os.path.basename(output_vcf)}: PharmCAT condemns that filename "
                    "as a gVCF before reading a byte of it, so a correct conversion "
                    "under this name would still be refused downstream."
                ),
            )

        # Every prerequisite above is checked before any tool runs. GATK refuses a
        # reference without its .dict (see ensure_sequence_dictionary).
        await asyncio.to_thread(ensure_sequence_dictionary, reference_path)

        # Chunked for the same reason as the CRAM route: never buffer the upload.
        with open(input_path, "wb") as f:
            while chunk := await file.read(UPLOAD_CHUNK_BYTES):
                f.write(chunk)

        logger.info(f"Job {local_job_id}: Saved gVCF to {input_path}")


        # to_thread under the semaphore, exactly like the other conversions: two
        # GenotypeGVCFs passes over a whole-genome gVCF run for minutes and must not
        # stall the event loop, and therefore /health.
        async with _to_thread_semaphore:
            stats = await asyncio.to_thread(
                convert_gvcf_to_vcf,
                local_job_id,
                input_path,
                work_dir,
                output_vcf,
                reference_path,
                PHARMCAT_POSITIONS_PATH,
                source_build,
            )

        coverage = (
            f"{stats['n_pgx_positions_called']} of {stats['n_pharmcat_positions']} "
            f"PharmCAT positions carried a call"
        )
        # ONE dict, read twice below: the JobStep's output_data and this endpoint's own
        # response body. It used to be two identical literals, and only the response one
        # was ever executed by a test (JobClient is stubbed to raise in the unit
        # environment), so renaming a key in the complete_step copy would have stripped
        # the coverage figures from every gVCF report -- app/utils/gvcf_provenance.py
        # reads exactly these names off the step row -- with the suite still green.
        coverage_data = {
            "n_pharmcat_positions": stats['n_pharmcat_positions'],
            "n_pgx_positions_called": stats['n_pgx_positions_called'],
            "n_positions_absent": stats['n_positions_absent'],
            "n_positions_uncertain": stats['n_positions_uncertain'],
            "target_build": "GRCh38",
            # The rename, for the same reason as the counts: only output_data reaches
            # the JobStep row, and gvcf_provenance.py reads these two names off it to
            # tell the reader the file that was genotyped is not byte-for-byte the one
            # they uploaded. They were in this endpoint's response body and nowhere
            # else, so the sentence could never render: measured on a real DeepVariant
            # -flavoured gVCF, where the service logged "renamed 1,140,050 <*>
            # reference-confidence allele(s)" and the report said nothing at all.
            "symbolic_allele_renamed_from": stats.get('symbolic_allele_renamed_from'),
            "n_symbolic_alleles_renamed": stats.get('n_symbolic_alleles_renamed'),
            # And the build the positions were expressed in, for the same reason: a
            # GRCh37 gVCF is genotyped over a lifted copy of PharmCAT's list and the
            # result lifted back, and gvcf_provenance.py has a paragraph saying so that
            # could not render -- "the reader is owed that", as its own comment puts it,
            # the positions this run emitted reference calls over not being the ones
            # PharmCAT ships.
            "positions_expressed_in": stats.get('positions_expressed_in'),
        }
        if job_client:
            await job_client.log_progress("gVCF genotyping completed", {
                "vcf_path": stats['vcf_path'],
                "vcf_size_bytes": stats['vcf_size_bytes'],
                "vcf_index": stats['vcf_index'],
            })
            # output_data, not just the message: only output_data lands on the JobStep
            # row, and the report reads these counts afterwards to say how much of
            # PharmCAT's position list the gVCF actually covered. Same contract as the
            # liftover step's counts.
            await job_client.complete_step(
                f"Genotyped into a plain VCF ({coverage})",
                output_data=dict(coverage_data),
            )

        return {
            "success": True,
            "job_id": local_job_id,
            "vcf_path": stats['vcf_path'],
            "vcf": stats['vcf_path'],  # Alternative field name, matching the other routes
            "vcf_index": stats['vcf_index'],
            # PharmCAT's own input: its positions alone, no-calls in its representation.
            # main.nf's GVCFToVCF hands this to PharmCATRun and vcf_path to everyone else.
            "pharmcat_vcf_path": stats['pharmcat_vcf_path'],
            "vcf_size_bytes": stats['vcf_size_bytes'],
            **coverage_data,
            "message": f"Genotyped {filename} into a plain VCF ({coverage})",
        }

    except HTTPException as e:
        # Do not relabel a deliberate 4xx as a 500 on the way out.
        _cleanup_dir(output_dir)
        logger.error(f"gVCF genotyping failed: {e.detail}")
        await _fail_step(job_client, f"gVCF genotyping failed: {e.detail}")
        raise
    except Exception as e:
        _cleanup_dir(output_dir)
        logger.exception(f"Error in gVCF genotyping: {e}")
        await _fail_step(job_client, f"gVCF genotyping failed: {str(e)}")
        raise HTTPException(status_code=500, detail=f"gVCF genotyping failed: {str(e)}")
    finally:
        _cleanup_dir(work_dir)


@app.post("/cancel")
async def cancel_workflow_job(request: CancelRequest):
    """
    Cancel a running workflow job.
    
    This is the standardized cancel endpoint that all containers should implement.
    It should:
    1. Find running processes for the given workflow_id/patient_id
    2. Terminate those processes gracefully
    3. Clean up any temporary files
    4. Return success/failure status
    """
    try:
        job_id = request.job_id
        patient_id = request.patient_id
        
        logger.info(f"Cancelling job {job_id} for patient {patient_id}")
        
        # Find and terminate processes
        terminated_count = 0
        
        # Method 1: Check our stored process registry
        if job_id in running_processes:
            process_info = running_processes[job_id]
            pid = process_info.get("pid")
            
            if pid and psutil.pid_exists(pid):
                try:
                    process = psutil.Process(pid)
                    process.terminate()
                    logger.info(f"Terminated process {pid} for job {job_id}")
                    terminated_count += 1
                except (psutil.NoSuchProcess, psutil.AccessDenied) as e:
                    logger.warning(f"Could not terminate process {pid}: {e}")
            
            # Remove from registry
            del running_processes[job_id]
        
        # Use existing jobs dictionary to find and cancel jobs. Matched on
        # zaro_job_id alone -- this used to also match any job whose input_file
        # or output_file *contained* patient_id as a substring, which is a
        # patient-wide selector, not a job-scoped one: two concurrent uploads
        # for the same patient share one patient_id, so cancelling one could
        # sweep in and rmtree the other's still-running BAM. It also compared
        # against a "workflow_id" key that variant_call() never sets, so that
        # half of the check was always False and the patient-substring half was
        # the only thing that ever matched. zaro_job_id is recorded on every
        # entry variant_call() creates, so an exact match is now available.
        jobs_cancelled = 0
        for gatk_job_id, job in jobs.items():
            if job.get("zaro_job_id") == job_id:

                # Mark job as cancelled
                job["status"] = "cancelled"
                job["message"] = "Job cancelled by user"
                jobs_cancelled += 1
                logger.info(f"Cancelled job {gatk_job_id}")
                
                # Clean up job-specific files
                cleanup_paths = []
                if job.get("input_file"):
                    cleanup_paths.append(job["input_file"])
                if job.get("output_file"):
                    cleanup_paths.append(job["output_file"])
                
                for path in cleanup_paths:
                    try:
                        if os.path.exists(path):
                            if os.path.isdir(path):
                                shutil.rmtree(path, ignore_errors=True)
                                logger.info(f"Cleaned up directory: {path}")
                            else:
                                os.remove(path)
                                logger.info(f"Cleaned up file: {path}")
                    except Exception as e:
                        logger.warning(f"Failed to cleanup {path}: {e}")
        
        if jobs_cancelled == 0:
            logger.warning(f"No jobs found for job {job_id} and patient {patient_id}")
        
        return {
            "success": True,
            "message": f"Cancelled job {job_id}",
            "terminated_processes": terminated_count,
            "job_id": job_id,
            "patient_id": patient_id
        }
        
    except Exception as e:
        logger.error(f"Error cancelling job {request.job_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to cancel job: {str(e)}")

if __name__ == '__main__':
    # Make sure GATK is installed and verify reference genomes
    try:
        result = subprocess.run(["gatk", "--version"], capture_output=True, text=True)
        logger.info(f"GATK version: {result.stdout.strip()}")

        # Ensure reference dictionaries exist
        ensure_reference_dictionaries()

        # Check if samtools is installed
        try:
            subprocess.run(["samtools", "--version"], capture_output=True, check=True)
            logger.info("Verified samtools is installed")
        except Exception as e:
            logger.error(f"Samtools check failed: {str(e)}")
    except Exception as e:
        logger.error(f"GATK not found or not executable: {str(e)}")

    # Start the FastAPI server
    uvicorn.run(app, host='0.0.0.0', port=5000, log_level="info") 