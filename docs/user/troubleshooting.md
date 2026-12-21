---
title: Troubleshooting
---

# Troubleshooting

Start with the state of the services and the logs:

```bash
docker compose ps                      # every service should be "healthy"
docker compose logs -f app             # or pharmcat, nextflow, pypgx, gatk-api, ...
curl http://localhost:8765/services-status
```

A failed job's own record is in its directory, `data/reports/<patient_id>/<job_id>/`:
Nextflow's `trace.txt` and `report.html`, and the PharmCAT pipeline log.

## The stack does not start

**`required variable DB_PASSWORD is missing a value`.** The `.env` templates ship
`DB_PASSWORD` and `SECRET_KEY` blank. Run `./start-docker.sh`, which generates both, or set
them yourself.

**The app exits with "SECRET_KEY is missing or still a tracked placeholder".** Same cause:
set `SECRET_KEY` in `.env` to a long random value.

**The app waits, and `pharmcat` is "starting" or "unhealthy".** On first start PharmCAT
waits for the genome downloader to stage its reference data, usually in 8-15 minutes; the
app waits until PharmCAT is healthy. `docker compose logs genome-downloader` shows the
download. On a slow connection it can take longer than the health check allows. Leave it to
finish, then `docker compose up -d`.

**A port is already in use.** The app's port is `BIND_ADDRESS` in `.env`. The other
services' ports are fixed in `compose.yml`; change one in `compose.override.yml`.

**On Apple Silicon or another ARM machine, the images will not run.** They are
`linux/amd64` only. Turn on Rosetta emulation in Docker Desktop.

**The FHIR server does not start, and its log says `HAPI-2031: Error loading
"file:///fhir-packages/..."`.** HAPI installs the HL7 Genomics Reporting IG and the two
packages it depends on from `docker/fhir-server/packages`, and one of the files it names is
missing there. Restore them (`git checkout -- docker/fhir-server/packages`; `sha256sum -c
SHA256SUMS` in that folder checks them), then `docker compose up -d`. The rest of the stack
runs without the FHIR server; only pushing a bundle to it fails.

## A job fails

**"Permission denied" from HLA typing or mtDNA, on Linux.** Those services run as uid 999
and need to write to `data/temp` and `data/versions`. `start-docker.sh` sets this up; if you
started the stack another way, run it once, or:

```bash
mkdir -p data/temp/mtdna data/versions
chmod 1777 data/temp data/temp/mtdna data/versions
```

**Run Demo says "this install has not cached that reference yet".** The demo is a CRAM
written against the 1000 Genomes GRCh38 analysis set, which the genome downloader caches
after it has staged the reference genomes: a 3.2 GB download on the first start. Wait for
it (`docker compose logs genome-downloader`, or `curl http://127.0.0.1:5050/status` until
`genomes.ref_cache_1kg_analysis_set.status` is `ready`) and try again. With
`REF_CACHE_ENABLED=false` the cache is never built and the demo cannot run. It is not built
either on an install updated from 0.3.2 with `DOWNLOAD_ON_STARTUP=false`: the downloader adds
the cache to staged genomes only on a start-up run, and its `/start-download` answers
`already_completed`. Remove that line from `.env` or set it to `true`, then
`docker compose up -d genome-downloader`; it fetches only the cache.

**FASTQ: "ALIGN_ENGINE=bwa needs bwa's index, and it is not built".** Build the alignment
index once: `./scripts/build-align-index.sh`. With `ALIGN_ENGINE=spark` the message names
GATK's index image instead; build that with `ALIGN_ENGINE=spark ./scripts/build-align-index.sh`.

**The report flags CYP2D6 or UGT2B15 for reads on ALT contigs, not re-aligned.** The
alignment put 20 or more of that locus's reads on GRCh38's ALT contigs as their primary
alignment, and ZaroPGx could not align them again; the alert gives the reason. Most often
the alignment index is missing: build it as above and run the sample again. Such reads
usually mean the alignment was not ALT-aware. Supplementary records on the ALT contigs,
the copies BWA's ALT-aware mode writes of reads it placed on the main chromosomes, are
not counted ({doc}`file-formats`).

**A CRAM is refused, naming contigs that cannot be decoded.** It was written against a
reference ZaroPGx does not hold ({doc}`file-formats`). Convert it to BAM with its own
reference (`samtools view -b -T <that FASTA> -o out.bam in.cram`) and upload the BAM.

**A GRCh37 VCF fails at liftover.** More than half of its variants could not be mapped to
GRCh38. Check that the file really is GRCh37/hg19.

**With GATK switched off, a CRAM, SAM, BCF, gVCF, FASTQ or genotype array fails.** Those
need GATK's service for conversion or alignment. Switch it back on.

**A job failed with "Interrupted: ZaroPGx restarted while this job was running".** The
`nextflow` service restarted during the run; it keeps its runs in memory, so the run was
lost. Upload the file again. A restart of the app alone does not lose a job: when the app
starts it watches every unfinished job again, and a run that finished meanwhile goes on to
its reports.

## The results look wrong

**Many genes are "Not called" from a VCF.** A variant-only VCF has no records where the
sample matches the reference, so neither PharmCAT nor PyPGx can tell reference from
not-sequenced. The report's notes say so. Either run it again with **Assume absent sites =
reference** ({doc}`usage`), accepting that uncovered positions will read as reference, or
upload the gVCF or the alignment instead.

**A gene shows several diplotypes joined by "or".** The input is unphased and more than one
diplotype fits. Phased data, or reads, can resolve it.

**No HLA calls.** HLA typing needs reads: a VCF cannot provide them.

**The PDF failed.** `docker compose logs app` names the error. With `PDF_FALLBACK=true`, a
WeasyPrint failure falls back to ReportLab, which produces a plainer PDF.
