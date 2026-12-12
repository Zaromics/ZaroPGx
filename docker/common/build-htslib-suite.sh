#!/bin/sh
# Build htslib, bcftools and samtools from the upstream release tarballs into a staging
# prefix, for a builder stage whose output the final image copies with
#   COPY --from=<stage> /opt/htslib-suite/usr/local/ /usr/local/
#
# Why not Debian's packages: trixie ships 1.21 (libhts3t64 1.21+ds), which Debian's
# tracker lists as vulnerable to the CRAM-decoder and GZI CVEs fixed upstream in
# 1.21.1 (CVE-2026-31962..31971), and gatk-api decodes uploaded CRAMs with it. The
# pharmcat and app images already build this same version the same way.
#
# Each tarball is checked against the SHA-256 GitHub records for the release asset,
# pinned below; a version with no pin stops the build. The app and pharmcat images
# build the same version in place and pin the same hashes
# (tests/test_htslib_suite_pins.py holds the three together).
#
# Usage: build-htslib-suite.sh [tool ...]   (default: htslib bcftools samtools)
# The final image needs the runtime libraries listed in RUNTIME_LIBS below.
set -eu

VERSION="${HTSLIB_SUITE_VERSION:-1.25}"
TOOLS="${*:-htslib bcftools samtools}"
STAGE=/opt/htslib-suite

sha256_of() {
    case "$1-$VERSION" in
        htslib-1.25) echo 158c271e4e2986bb2dd11283b640edc10c56695b293df77a109ce99480303730 ;;
        bcftools-1.25) echo f96e583d2315998645bb56756f1c8f230c489512db2655b0f623198ebc8a2d99 ;;
        samtools-1.25) echo 8bbd2b3cb447953149a74ab0b00e3ec4e88a789a27b8373a31fa6b5b2dee02b1 ;;
        *) echo "no SHA-256 pinned for $1 $VERSION" >&2; return 1 ;;
    esac
}

apt-get update
apt-get install -y --no-install-recommends \
    build-essential wget bzip2 ca-certificates \
    zlib1g-dev libbz2-dev liblzma-dev libcurl4-openssl-dev libdeflate-dev libncurses-dev

cd /tmp
for tool in $TOOLS; do
    sum=$(sha256_of "$tool")
    wget -q "https://github.com/samtools/${tool}/releases/download/${VERSION}/${tool}-${VERSION}.tar.bz2"
    echo "${sum}  ${tool}-${VERSION}.tar.bz2" | sha256sum -c -
    tar -xjf "${tool}-${VERSION}.tar.bz2"
    (
        cd "${tool}-${VERSION}"
        ./configure --prefix=/usr/local
        make -j"$(nproc)"
        make install DESTDIR="${STAGE}"
    )
done

# bcftools and samtools link against the htslib they were configured next to; the
# staged tree is complete on its own.
ls "${STAGE}/usr/local/bin"

# RUNTIME_LIBS (trixie package names): zlib1g libbz2-1.0 liblzma5 libcurl4t64
# libdeflate0 libncursesw6
