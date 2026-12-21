# The upstream pipeline's own image, used as a base rather than run as a
# pipeline. It already carries every tool this service needs -- mutserve 2.0.3,
# haplogrep3 (upgraded below), haplocheck 1.3.3,
# and the R/rmarkdown/pandoc stack that renders upstream's report.Rmd -- so the
# sidecar invokes those directly.
#
# Deliberately NOT running upstream's Nextflow pipeline in here: that needs a
# mounted Docker socket, which is exactly what got the hlatyping service
# disabled (see the commented block in compose.yml).
FROM quay.io/genepi/mtdna-server-2:v2.1.16

RUN groupadd -r mtuser && useradd -r -g mtuser mtuser

# curl for the Docker HEALTHCHECK; the rest is the FastAPI surface. pip comes
# from the base image's conda root env, which also owns python 3.9+. The web stack
# is pinned, so a rebuild installs what was tested (tests/test_service_web_pins.py),
# at the newest releases that still support Python 3.9; last refreshed 2026-12-12.
RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && pip install --no-cache-dir \
       "uvicorn[standard]==0.39.0" gunicorn==23.0.0 fastapi==0.128.8 starlette==0.49.3 \
       pydantic==2.13.5 python-multipart==0.0.20 httpx==0.28.1 httptools==0.9.0 psutil==7.2.2 \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# haplogrep3 3.3.2 over the base image's 3.2.2: upstream mtdna-server-2 has not
# released since v2.1.16. 3.2.2..3.3.2 is a graphviz fix and tree-repository
# handling, no classifier change, and classifying haplogrep3's example-wgs.vcf gives
# identical output on both. The tree stays phylotree-fu-rcrs: 1.3 differs from 1.2
# only in its version and citation fields. Only the jar and launcher are replaced,
# so the base image's haplogrep3.yaml and trees/ survive; install-tree registers 1.3.
# HAPLOGREP_RELEASE, not HAPLOGREP_VERSION: the base image already sets that as an
# ENV, and a same-named ARG only wins under BuildKit.
ARG HAPLOGREP_RELEASE=3.3.2
ARG PHYLOTREE=phylotree-fu-rcrs@1.3
# Both downloads are checked against the SHA-256 GitHub publishes for the release
# asset: the haplogrep3 tarball, and the tree package install-tree fetches
# (tests/test_image_downloads_verified.py).
ARG HAPLOGREP_SHA256=957165143ddd7d6ad9f34cc3af56b784fc236081e031c99bea4a574d6ad70959
ARG PHYLOTREE_PACKAGE_SHA256=ffb1d30c57b2d72d4451785f6a1c7c9ecce273971d2fafaa01f0ca94c566ced1
RUN mkdir /tmp/hg \
    && curl -fsSL -o /tmp/hg/haplogrep3.tar.gz "https://github.com/genepi/haplogrep3/releases/download/v${HAPLOGREP_RELEASE}/haplogrep3-${HAPLOGREP_RELEASE}-linux.tar.gz" \
    && echo "${HAPLOGREP_SHA256}  /tmp/hg/haplogrep3.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/hg/haplogrep3.tar.gz -C /tmp/hg \
    && cp /tmp/hg/haplogrep3.jar /tmp/hg/haplogrep3 /opt/haplogrep/ \
    && rm -rf /tmp/hg \
    && cd /opt/haplogrep && ./haplogrep3 install-tree "${PHYLOTREE}" \
    && echo "${PHYLOTREE_PACKAGE_SHA256}  trees/${PHYLOTREE%@*}/${PHYLOTREE#*@}/package.zip" | sha256sum -c -
ENV HAPLOGREP_VERSION=${HAPLOGREP_RELEASE}

WORKDIR /app

COPY docker/mtdna-server-2/app.py .
COPY docker/mtdna-server-2/report.Rmd .
COPY docker/mtdna-server-2/files/ /opt/mtdna-files/
# mtDNA-Server 2's MIT licence, which has to travel with report.Rmd and
# rcrs_mutserve.fasta, copied from it.
COPY docker/mtdna-server-2/LICENSE.mtdna-server-2 /opt/mtdna-files/
COPY app/utils/job_client.py /job-client/
COPY app/utils/shared_input.py /job-client/
COPY app/utils/reference_layout.py config/references.json /job-client/
# The liftover chain's pinned SHA-256, checked before an hg19 lift uses it.
COPY app/utils/liftover_chain.py /job-client/
COPY app/mtdna/ /mtdna-lib/mtdna/

# Pre-built here, as root: /opt/mtdna-files stays root-owned below (only /app,
# /data, /job-client and /mtdna-lib are chowned to mtuser), and bcftools/gatk
# cannot lazily create a .fai/.dict next to the FASTA at request time -- the
# directory itself isn't group/other-writable, so the attempt fails with
# "Permission denied" the first time the VCF path's `bcftools norm -f` or a
# hg19 `gatk LiftoverVcf -R` runs. samtools dict, not gatk
# CreateSequenceDictionary: identical output GATK reads, one fewer JVM start.
RUN samtools faidx /opt/mtdna-files/rcrs_mutserve.fasta \
    && samtools dict /opt/mtdna-files/rcrs_mutserve.fasta \
       -o /opt/mtdna-files/rcrs_mutserve.dict

RUN mkdir -p /data && chown -R mtuser:mtuser /app /data /job-client /mtdna-lib

ENV HOME=/tmp

USER mtuser

EXPOSE 5000

HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
  CMD curl -f http://localhost:5000/health || exit 1

# ONE worker, for the same reason as docker/zarohla/Dockerfile: the
# running_processes registry below is module-level state, so a second worker
# gets its own copy and POST /cancel lands on the wrong one about half the time.
# --preload does not fix it (fork happens after import, mutation after fork).
# It is also what lets this write a single /data/mtdna_progress.log rather than
# a per-pid one; tests/test_log_rotation_252.py pins that.
#
# --worker-tmp-dir /dev/shm: the arbiter kills a worker whose heartbeat file goes
# 30 s without an update, and by default that file sits in /tmp, on the same disk a
# whole-genome upload is being written to (Starlette spools the request there, then
# the handler copies it to /data). Storing a 41 GB BAM, the heartbeat stalled and the
# worker was SIGKILLed mid-request, twice per job. tmpfs is not behind that disk.
CMD ["gunicorn", "app:app", "--workers", "1", \
     "--worker-class", "uvicorn.workers.UvicornWorker", \
     "--worker-tmp-dir", "/dev/shm", \
     "--bind", "0.0.0.0:5000"]
