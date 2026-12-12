FROM python:3.12

LABEL maintainer="ZaroPGx (wrapper only)"
LABEL description="PharmCAT Wrapper Service with FastAPI"
LABEL version="3.4.0"

WORKDIR /pharmcat

# Install system dependencies
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
    wget \
    unzip \
    curl \
    build-essential \
    git \
    autoconf \
    automake \
    libtool \
    pkg-config \
    zlib1g-dev \
    libbz2-dev \
    liblzma-dev \
    ca-certificates \
    apt-utils \
    apt-transport-https \
    gpg \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/* \
    && update-ca-certificates

# Install Java 17 (as per PharmCAT). apt trusts the Adoptium key only after the
# download is checked to hold exactly the key Adoptium documents, by fingerprint
# (tests/test_image_downloads_verified.py).
ARG ADOPTIUM_KEY_FINGERPRINT=3B04D753C9050D9A5D343F39843C48A565F8F04B
RUN curl -fsSL https://packages.adoptium.net/artifactory/api/gpg/key/public -o /tmp/adoptium.asc && \
    test "$(gpg --show-keys --with-colons /tmp/adoptium.asc | awk -F: '/^pub/{p=1;next} p&&/^fpr/{print $10;p=0}')" = "${ADOPTIUM_KEY_FINGERPRINT}" && \
    gpg --dearmor -o /etc/apt/keyrings/adoptium.gpg /tmp/adoptium.asc && rm /tmp/adoptium.asc && \
    echo "deb [signed-by=/etc/apt/keyrings/adoptium.gpg] https://packages.adoptium.net/artifactory/deb $(awk -F= '/^VERSION_CODENAME/{print$2}' /etc/os-release) main" \
      | tee /etc/apt/sources.list.d/adoptium.list && \
    apt-get update && \
    apt-get -y install --no-install-recommends temurin-17-jdk && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

# Install bcftools, htslib, and samtools from source (as per PharmCAT), each tarball
# checked against the SHA-256 GitHub records for the asset (tests/test_htslib_suite_pins.py).
ENV BCFTOOLS_VERSION=1.25
ENV HTSLIB_VERSION=1.25
ENV SAMTOOLS_VERSION=1.25
ARG HTSLIB_SHA256=158c271e4e2986bb2dd11283b640edc10c56695b293df77a109ce99480303730
ARG BCFTOOLS_SHA256=f96e583d2315998645bb56756f1c8f230c489512db2655b0f623198ebc8a2d99
ARG SAMTOOLS_SHA256=8bbd2b3cb447953149a74ab0b00e3ec4e88a789a27b8373a31fa6b5b2dee02b1
RUN wget https://github.com/samtools/htslib/releases/download/${HTSLIB_VERSION}/htslib-${HTSLIB_VERSION}.tar.bz2 && \
    wget https://github.com/samtools/bcftools/releases/download/${BCFTOOLS_VERSION}/bcftools-${BCFTOOLS_VERSION}.tar.bz2 && \
    wget https://github.com/samtools/samtools/releases/download/${SAMTOOLS_VERSION}/samtools-${SAMTOOLS_VERSION}.tar.bz2 && \
    echo "${HTSLIB_SHA256}  htslib-${HTSLIB_VERSION}.tar.bz2" | sha256sum -c - && \
    echo "${BCFTOOLS_SHA256}  bcftools-${BCFTOOLS_VERSION}.tar.bz2" | sha256sum -c - && \
    echo "${SAMTOOLS_SHA256}  samtools-${SAMTOOLS_VERSION}.tar.bz2" | sha256sum -c - && \
    tar -xjf htslib-${HTSLIB_VERSION}.tar.bz2 && \
    tar -xjf bcftools-${BCFTOOLS_VERSION}.tar.bz2 && \
    tar -xjf samtools-${SAMTOOLS_VERSION}.tar.bz2 && \
    cd htslib-${HTSLIB_VERSION} && \
    ./configure --prefix=/usr/local && \
    make -j$(nproc) && \
    make install && \
    cd ../bcftools-${BCFTOOLS_VERSION} && \
    ./configure --prefix=/usr/local && \
    make -j$(nproc) && \
    make install && \
    cd ../samtools-${SAMTOOLS_VERSION} && \
    ./configure --prefix=/usr/local && \
    make -j$(nproc) && \
    make install && \
    cd .. && \
    rm -rf htslib-${HTSLIB_VERSION} bcftools-${BCFTOOLS_VERSION} samtools-${SAMTOOLS_VERSION} \
           htslib-${HTSLIB_VERSION}.tar.bz2 bcftools-${BCFTOOLS_VERSION}.tar.bz2 samtools-${SAMTOOLS_VERSION}.tar.bz2 && \
    ldconfig

# Environment variables for PharmCAT tools
ENV BCFTOOLS_PATH=/usr/local/bin/bcftools
ENV BGZIP_PATH=/usr/local/bin/bgzip
ENV HTSLIB_PATH=/usr/local
ENV PCAT_PLATFORM=docker
ENV PATH="/pharmcat:/usr/local/bin:${PATH}"

# Download PharmCAT distribution from GitHub, checked against the SHA-256 GitHub
# publishes for the release asset (tests/test_image_downloads_verified.py).
ARG PHARMCAT_VERSION
ARG PHARMCAT_PIPELINE_SHA256=8b3f3fc559a80c00b2dc38ba1c9f617f2271060338a7ca550e4213381556e212
RUN wget -q https://github.com/PharmGKB/PharmCAT/releases/download/v${PHARMCAT_VERSION}/pharmcat-pipeline-${PHARMCAT_VERSION}.tar.gz \
    && echo "${PHARMCAT_PIPELINE_SHA256}  pharmcat-pipeline-${PHARMCAT_VERSION}.tar.gz" | sha256sum -c - \
    && mkdir -p /pharmcat/pipeline \
    && tar -xzf pharmcat-pipeline-${PHARMCAT_VERSION}.tar.gz -C /pharmcat/pipeline \
    && rm pharmcat-pipeline-${PHARMCAT_VERSION}.tar.gz

# Set up PharmCAT directory structure (aligned with official layout)
RUN mkdir -p /pharmcat/pcat /pharmcat/data

# Debug: List pipeline dir contents to check file structure
RUN ls -la /pharmcat/pipeline/

# Copy PharmCAT preprocessor components from pipeline distribution
# First, find and copy the JAR file (it might be named differently)
RUN find /pharmcat/pipeline -name "*.jar" -exec cp {} /pharmcat/pharmcat.jar \; && \
    echo "JAR file copied successfully" && \
    ls -la /pharmcat/pharmcat.jar

# Verify the JAR file is accessible and has proper permissions
RUN echo "Verifying JAR file..." && \
    ls -la /pharmcat/pharmcat.jar && \
    file /pharmcat/pharmcat.jar && \
    echo "JAR file verification complete"

# Copy other components (with error handling for missing files)
RUN if [ -f "/pharmcat/pipeline/pharmcat_vcf_preprocessor" ]; then \
        cp /pharmcat/pipeline/pharmcat_vcf_preprocessor /pharmcat/; \
    else \
        echo "Warning: pharmcat_vcf_preprocessor not found"; \
    fi && \
    if [ -f "/pharmcat/pipeline/pharmcat_pipeline" ]; then \
        cp /pharmcat/pipeline/pharmcat_pipeline /pharmcat/; \
    else \
        echo "Warning: pharmcat_pipeline not found"; \
    fi && \
    if [ -f "/pharmcat/pipeline/pharmcat_positions.vcf" ]; then \
        cp /pharmcat/pipeline/pharmcat_positions.vcf* /pharmcat/; \
    else \
        echo "Warning: pharmcat_positions.vcf not found"; \
    fi && \
    if [ -f "/pharmcat/pipeline/pharmcat_regions.bed" ]; then \
        cp /pharmcat/pipeline/pharmcat_regions.bed /pharmcat/; \
    else \
        echo "Warning: pharmcat_regions.bed not found"; \
    fi

# Copy reference genome files to pipeline directory where PharmCAT expects them
RUN if [ -f "/pharmcat/reference.fna.bgz" ]; then \
        cp /pharmcat/reference.fna.bgz /pharmcat/pipeline/; \
        echo "Reference genome copied to pipeline directory"; \
    else \
        echo "Warning: reference.fna.bgz not found"; \
    fi && \
    if [ -f "/pharmcat/reference.fna.bgz.gzi" ]; then \
        cp /pharmcat/reference.fna.bgz.gzi /pharmcat/pipeline/; \
        echo "Reference genome index copied to pipeline directory"; \
    else \
        echo "Warning: reference.fna.bgz.gzi not found"; \
    fi

# Set permissions for files that exist
RUN chmod 755 /pharmcat/pharmcat.jar && \
    if [ -f "/pharmcat/pharmcat_vcf_preprocessor" ]; then chmod 755 /pharmcat/pharmcat_vcf_preprocessor; fi && \
    if [ -f "/pharmcat/pharmcat_pipeline" ]; then chmod 755 /pharmcat/pharmcat_pipeline; fi

# Set up pcat directory with Python modules (if they exist in pipeline)
RUN if [ -d "/pharmcat/pipeline/pcat" ]; then \
        cp -r /pharmcat/pipeline/pcat/* /pharmcat/pcat/; \
    fi

# Install uv for modern Python package management
# uv from Astral's image, pinned by version and digest (tests/test_dockerfile_uv_pin.py).
COPY --from=ghcr.io/astral-sh/uv:0.13.12@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb /uv /uvx /usr/local/bin/

# Install PharmCAT Python dependencies (inside the container, NOT the wrapper)
RUN uv pip install --system -r /pharmcat/pipeline/requirements.txt

# Add PharmCAT pipeline scripts to path and verify installation
RUN chmod +x /pharmcat/pipeline/pharmcat_pipeline && \
    ln -sf /pharmcat/pipeline/pharmcat_pipeline /usr/local/bin/pharmcat_pipeline && \
    # Create a symlink in the pipeline directory so the script can find the JAR
    ln -sf /pharmcat/pharmcat.jar /pharmcat/pipeline/pharmcat.jar && \
    echo "Verifying PharmCAT installation..." && \
    ls -la /pharmcat/ && \
    ls -la /pharmcat/pipeline/ && \
    echo "Testing pharmcat_pipeline command..." && \
    pharmcat_pipeline --version && \
    echo "Testing pharmcat_pipeline help..." && \
    pharmcat_pipeline --help | head -5

# Install wrapper API dependencies
# The web stack is pinned like the science stack, so a rebuild installs what was
# tested (tests/test_service_web_pins.py). Last refreshed 2026-12-12.
RUN uv pip install --system \
    requests==2.34.2 \
    psutil==7.2.2 \
    fastapi==0.168.0 \
    starlette==1.10.0 \
    pydantic==2.14.4 \
    uvicorn==0.56.0 \
    httpx==0.29.0 \
    python-multipart==0.0.34

# Copy the wrapper script, start script, and workflow client
COPY docker/pharmcat/pharmcat.py /app/
COPY docker/pharmcat/definitions.py /app/
COPY docker/pharmcat/start.sh /start.sh
COPY app/utils/job_client.py /job-client/
COPY app/utils/allele_translate.py /lexicon-lib/allele_translate.py
COPY app/utils/pharmcat_assume_ref.py /assume-ref-lib/pharmcat_assume_ref.py
ENV PYTHONPATH="/assume-ref-lib:${PYTHONPATH}"
COPY lexicon/allele_map_pypgx_to_pharmcat.json /lexicon/allele_map_pypgx_to_pharmcat.json
ENV ALLELE_MAP_JSON=/lexicon/allele_map_pypgx_to_pharmcat.json
RUN chmod +x /start.sh

# Create data directory and set up volume
RUN mkdir -p /data /tmp/pharmcat && \
    chmod -R 777 /tmp/pharmcat
VOLUME /data

# Environment variables
ENV DATA_DIR=/data
ENV TEMP_DIR=/tmp/pharmcat
ENV PHARMCAT_PIPELINE_DIR=/pharmcat/pipeline
ENV PHARMCAT_JAR=/pharmcat/pharmcat.jar
ENV PHARMCAT_HOME=/pharmcat
ENV CLASSPATH=/pharmcat/pharmcat.jar

# FastAPI port
EXPOSE 5000

HEALTHCHECK --interval=30s --timeout=10s --start-period=40s --retries=3 \
  CMD curl -f http://localhost:5000/health || exit 1

# API working directory
WORKDIR /app

# Launch FastAPI via the start script
CMD ["/start.sh"]
