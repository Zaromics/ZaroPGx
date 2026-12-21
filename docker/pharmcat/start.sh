#!/bin/sh

echo "Starting PharmCAT service..."
echo "Checking Java version:"
java -version

echo "Checking PharmCAT installation:"
# Check for pharmcat_pipeline (the correct command)
PHARMCAT_PATH=$(which pharmcat_pipeline 2>/dev/null)
if [ -z "$PHARMCAT_PATH" ]; then
        echo "ERROR: pharmcat_pipeline command not found!"
    echo "Checking pipeline directory contents:"
        ls -la /pharmcat/pipeline/
else
    echo "pharmcat_pipeline found at: $PHARMCAT_PATH"
    echo "Getting PharmCAT version:"
    pharmcat_pipeline --version
fi

# Check for bcftools and bgzip
echo "Checking required tools:"
echo "bcftools: $(which bcftools)"
echo "bgzip: $(which bgzip)"

# PharmCAT's GRCh38 (reference.fna.bgz, .fai, .gzi) is staged by the genome downloader
# at the path config/references.json names, under /reference (read-only here), and
# checked there against its pin. pharmcat_pipeline looks for it beside itself, so it is
# linked into /pharmcat. The links are made even while the downloader is still
# fetching it: they resolve as soon as it is staged.
PHARMCAT_FASTA=$(python3 -c 'import sys; sys.path.append("/job-client"); import reference_layout; print(reference_layout.path("pharmcat_grch38", "/reference"))')
for suffix in "" .fai .gzi; do
    ln -sfn "${PHARMCAT_FASTA}${suffix}" "/pharmcat/reference.fna.bgz${suffix}"
done
if [ -f "$PHARMCAT_FASTA" ] && [ -f "${PHARMCAT_FASTA}.gzi" ]; then
    echo "PharmCAT's reference: $PHARMCAT_FASTA"
else
    echo "PharmCAT's reference is not staged yet at $PHARMCAT_FASTA; the genome downloader fetches it"
fi

# Execute the command to verify it works
echo "Testing PharmCAT pipeline command:"
pharmcat_pipeline --help | head -n 5

# Write version manifest (runtime stamps; not git-tracked — see .gitignore)
mkdir -p /data/versions
PC_VER=${PHARMCAT_VERSION}
if [ -z "$PC_VER" ]; then
  # Try to parse from pharmcat_pipeline --version output
  PC_VER=$(pharmcat_pipeline --version 2>/dev/null | head -n1 | sed 's/[^0-9.]*\([0-9][0-9.]*\).*/\1/')
fi
# The components are the tools PharmCAT's VCF preprocessor runs on every job; the
# report credits them at these versions.
BCFTOOLS_VER=$(bcftools --version 2>/dev/null | sed -n 's/^bcftools \([0-9][0-9.]*\).*/\1/p' | head -n1)
HTSLIB_VER=$(bcftools --version 2>/dev/null | sed -n 's/^Using htslib \([0-9][0-9.]*\).*/\1/p' | head -n1)
echo "{\"name\":\"PharmCAT\",\"version\":\"${PC_VER:-unknown}\",\"components\":{\"bcftools\":\"${BCFTOOLS_VER:-unknown}\",\"htslib\":\"${HTSLIB_VER:-unknown}\"}}" > /data/versions/pharmcat.json

# PharmCAT's allele definitions and phenotypes, in the small shape the report reads
# (docker/pharmcat/definitions.py): which other diplotype the same genotypes could have
# been called, for a call resting on an arrangement an unphased file does not determine.
# Written beside the run data both containers mount rather than committed, because the
# definitions are ClinPGx's (CC-BY-SA-4.0, as the Credits page records). Never fatal:
# without it the report says nothing about arrangements, as every release before it did.
echo "Publishing PharmCAT's allele definitions..."
PHARMCAT_VERSION="${PC_VER}" python3 /app/definitions.py \
    || echo "Warning: allele definitions were not published; reports will not name arrangement alternatives"

echo "Starting FastAPI app..."
python3 /app/pharmcat.py
