#!/bin/bash
# Make DIR the PyPGx bundle at the pinned commit, or refuse.
#
# Usage: pypgx_bundle.sh DIR TAG COMMIT URL
#
# The image clones the bundle at build time and checks it is COMMIT
# (Dockerfile.pypgx, ARG PYPGX_BUNDLE_COMMIT, carried into the container as ENV).
# This is the same check at container start. A bundle at COMMIT is used as it is.
# A missing bundle, or one at any other commit, is replaced by a clone of TAG from
# URL, which must be at COMMIT too. Exits 1, leaving DIR as it was, when COMMIT is
# empty or no bundle at COMMIT can be had.
set -u

dir=$1
tag=$2
commit=$3
url=$4

if [ -z "$commit" ]; then
    echo "PYPGX_BUNDLE_COMMIT is empty: the PyPGx bundle cannot be checked; refusing to start" >&2
    exit 1
fi

head_of() {
    git -C "$1" rev-parse HEAD 2>/dev/null
}

found=""
if [ -d "$dir" ]; then
    found=$(head_of "$dir")
    if [ "$found" = "$commit" ]; then
        echo "PyPGx bundle at $dir is at the pinned commit $commit"
        exit 0
    fi
    echo "PyPGx bundle at $dir is at ${found:-no readable commit}, not the pinned $commit; cloning $tag"
else
    echo "PyPGx bundle not found at $dir; cloning $tag"
fi

staging="$dir.new"
rm -rf "$staging"
if ! git clone --quiet --branch "$tag" --depth 1 "$url" "$staging"; then
    rm -rf "$staging"
    echo "Cloning the PyPGx bundle $tag from $url failed; refusing to start" >&2
    exit 1
fi
cloned=$(head_of "$staging")
if [ "$cloned" != "$commit" ]; then
    rm -rf "$staging"
    echo "PyPGx bundle $tag from $url is at ${cloned:-no readable commit}, not the pinned $commit; refusing to start" >&2
    exit 1
fi
rm -rf "$dir"
mv "$staging" "$dir"
echo "PyPGx bundle at $dir is now the pinned commit $commit"
