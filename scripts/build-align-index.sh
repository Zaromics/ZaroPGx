#!/usr/bin/env bash
#
# Build the FASTQ lane's alignment reference and the index its aligner reads.
#
# A host-side prerequisite, run once, not part of any image build. Two reasons it
# cannot be an off-the-shelf download:
#
#   1. PyPGx requires alignment to MAIN CONTIGS ONLY -- ALT contigs reduce
#      variant-calling sensitivity -- with exactly one exception,
#      chr22_KI270879v1_alt, which carries GSTT1 and must be present or that gene
#      cannot be called at all. AWS iGenomes ships hs38DH (ALT-bearing, wrong);
#      Broad's ALT-free tarball omits the GSTT1 contig (also wrong). Nothing
#      published satisfies both halves.
#   2. The result is ~3.15 GB of FASTA plus a multi-GB index image. That does not
#      belong in a published Docker image.
#
# Which index follows gatk-api's ALIGN_ENGINE, read from this script's environment:
#   bwa (default)  bwa's own .amb/.ann/.bwt/.pac/.sa beside the FASTA (`bwa index`,
#                  with the bwa the gatk-api image ships). Measured 2026-12-15: 57 min
#                  on one CPU, under 8 GB of memory, 5.4 GB on disk.
#   spark          GATK's index image, `.img` (BwaMemIndexImageCreator). GATK's
#                  format: BwaSpark loads it and nothing else, and bwa cannot read it.
# Both can sit beside the FASTA; run once with each to switch engines either way.
#
# Expect either to take roughly an hour and several GB of RAM.
#
# Usage:
#   [ALIGN_ENGINE=spark] scripts/build-align-index.sh [OUT_DIR] [SOURCE_FASTA]
#
# OUT_DIR defaults to $ZAROPGX_ALIGN_REFERENCE, then the folder config/references.json
# names for it (reference/GRCh38/align); SOURCE_FASTA to the manifest's hg38.

set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
IMAGE="${ZAROPGX_ALIGN_IMAGE:-zaromicsresearch/zaropgx-gatk-api:0.4.8}"
DOCKER="${DOCKER:-docker}"

# A field of config/references.json (an entry's "path", or its first former name,
# "was"): with the host's python3, or the image's.
manifest_field() {
  local read='import json, sys; v = json.load(open(sys.argv[1]))["entries"][sys.argv[2]][sys.argv[3]]; print(v[0] if isinstance(v, list) else v)'
  if command -v python3 >/dev/null 2>&1; then
    python3 -c "$read" "$ROOT/config/references.json" "$1" "$2"
  else
    $DOCKER run --rm -v "$ROOT/config:/cfg:ro" --entrypoint python3 "$IMAGE" \
      -c "$read" /cfg/references.json "$1" "$2"
  fi
}
manifest_path() { manifest_field "$1" path; }
ALIGN_REL="$(manifest_path grch38_align)"
OLD_REL="$(manifest_field grch38_align was)"

OUT_DIR="${1:-${ZAROPGX_ALIGN_REFERENCE:-$ROOT/reference/$(dirname "$ALIGN_REL")}}"
SOURCE_FASTA="${2:-$ROOT/reference/$(manifest_path hg38)}"
TARGET="${OUT_DIR}/$(basename "$ALIGN_REL")"
ENGINE="$(echo "${ALIGN_ENGINE:-bwa}" | tr '[:upper:]' '[:lower:]')"
case "$ENGINE" in
  bwa) INDEX_FILE="${TARGET}.bwt" ;;
  spark) INDEX_FILE="${TARGET}.img" ;;
  *) echo "ALIGN_ENGINE=$ENGINE is not bwa or spark." >&2; exit 1 ;;
esac

if [ ! -f "$SOURCE_FASTA" ]; then
  echo "Source FASTA not found: $SOURCE_FASTA" >&2
  echo "Point argument 2 at a GRCh38 FASTA that contains chr22_KI270879v1_alt." >&2
  exit 1
fi
if [ ! -f "${SOURCE_FASTA}.fai" ]; then
  echo "Source FASTA is not indexed (${SOURCE_FASTA}.fai missing)." >&2
  exit 1
fi
if ! grep -q "^chr22_KI270879v1_alt" "${SOURCE_FASTA}.fai"; then
  echo "Source FASTA has no chr22_KI270879v1_alt contig, so GSTT1 could not be" >&2
  echo "called from reads aligned against it. Refusing to build a reference that" >&2
  echo "silently drops a pharmacogene." >&2
  exit 1
fi

mkdir -p "$OUT_DIR"
ABS_OUT="$(cd "$OUT_DIR" && pwd)"

# Before 0.4.8 the files were named pypgx_grch38.*. Under reference/ the genome
# downloader moves them on its first start; in a folder of its own
# (ZAROPGX_ALIGN_REFERENCE) they are renamed here, a link left at each old name so
# 0.4.7 still finds them. Either way the index is not built again.
OLD_STEM="$(basename "$OLD_REL" .fasta)"
NEW_STEM="$(basename "$TARGET" .fasta)"
IN_TREE_OLD="$ROOT/reference/$OLD_REL"
if [ ! -e "$TARGET" ] && [ -f "$IN_TREE_OLD" ] && [ ! -L "$IN_TREE_OLD" ] \
   && [ "$ABS_OUT" = "$(cd "$ROOT/reference" && pwd)/$(dirname "$ALIGN_REL")" ]; then
  echo "reference/$(dirname "$OLD_REL")/ holds the alignment reference under its 0.4.7 name."
  echo "Start the stack: the genome downloader moves it to $(dirname "$ALIGN_REL")/, index and all."
  exit 0
fi
if [ ! -e "$TARGET" ] && [ -f "$OUT_DIR/$OLD_STEM.fasta" ]; then
  echo "==> Renaming $OUT_DIR/$OLD_STEM.* to $NEW_STEM.* (their 0.4.7 names)"
  for old in "$OUT_DIR/$OLD_STEM".*; do
    [ -L "$old" ] && continue
    new="$OUT_DIR/$NEW_STEM.${old##*/$OLD_STEM.}"
    [ -e "$new" ] && continue
    mv "$old" "$new"
    ln -s "$(basename "$new")" "$old" || echo "    (no link left at $old)"
  done
fi

if [ -f "$INDEX_FILE" ]; then
  echo "The $ENGINE index is already present ($INDEX_FILE) -- nothing to do."
  echo "Delete it to force a rebuild."
  exit 0
fi

echo "==> Building the alignment reference: GRCh38 main contigs + chr22_KI270879v1_alt"
if [ ! -f "$TARGET" ]; then
  CONTIGS=$(awk '$1 ~ /^chr([0-9]+|X|Y|M)$/ {print $1}' "${SOURCE_FASTA}.fai")
  echo "    main contigs: $(echo "$CONTIGS" | wc -w) + chr22_KI270879v1_alt"
  # Written aside and renamed: an interrupted run must not leave a truncated
  # $TARGET that the next run would take for a finished one and index.
  if command -v samtools >/dev/null 2>&1; then
    # shellcheck disable=SC2086
    samtools faidx "$SOURCE_FASTA" $CONTIGS chr22_KI270879v1_alt > "${TARGET}.partial"
  else
    # samtools is not a documented host prerequisite; the image below ships it.
    echo "    no samtools on this host; running it inside ${IMAGE}"
    SOURCE_DIR="$(cd "$(dirname "$SOURCE_FASTA")" && pwd)"
    # shellcheck disable=SC2086
    $DOCKER run --rm -v "$SOURCE_DIR":/src:ro "$IMAGE" \
      samtools faidx "/src/$(basename "$SOURCE_FASTA")" $CONTIGS chr22_KI270879v1_alt \
      > "${TARGET}.partial"
  fi
  mv "${TARGET}.partial" "$TARGET"
else
  echo "    reference already built, reusing $TARGET"
fi

echo "==> Creating the sequence dictionary and the $ENGINE index (expect ~1 hour)"
# bwa index writes its five files under a prefix of its own; they are moved into
# place only once all five exist, so an interrupted run leaves no .bwt that the
# check above would take for a finished index.
$DOCKER run --rm -v "$ABS_OUT":/ref --memory=16g -e ENGINE="$ENGINE" "$IMAGE" sh -lc '
set -e
R=/ref/'"$(basename "$TARGET")"'
[ -f "$R.fai" ] || samtools faidx "$R"
[ -f "${R%.fasta}.dict" ] || gatk CreateSequenceDictionary -R "$R"
if [ "$ENGINE" = spark ]; then
  gatk --java-options "-Xmx12g" BwaMemIndexImageCreator -I "$R" -O "${R}.img"
else
  bwa index -p "${R}.partial" "$R"
  for s in amb ann pac sa bwt; do mv "${R}.partial.$s" "${R}.$s"; done
fi
'

echo "==> Done. Reference files:"
ls -la "$OUT_DIR"
