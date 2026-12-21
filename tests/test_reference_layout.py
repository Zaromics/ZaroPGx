"""config/references.json and the move from 0.4.7's reference/ layout to it."""

import json
import os
import re
from pathlib import Path

import pytest

from app.utils import reference_layout as layout

REPO = Path(__file__).resolve().parents[1]

OLD_TREE = {
    "hg38/Homo_sapiens_assembly38.fasta": "hg38",
    "hg38/Homo_sapiens_assembly38.fasta.fai": "hg38 fai",
    "hg38/Homo_sapiens_assembly38.dict": "hg38 dict",
    "hg19/ucsc.hg19.fasta": "hg19",
    "hg19/ucsc.hg19.fasta.fai": "hg19 fai",
    "grch37/human_g1k_v37.fasta": "b37",
    "pypgx/pypgx_grch38.fasta": "align",
    "pypgx/pypgx_grch38.fasta.img": "img",
    "pypgx/pypgx_grch38.fasta.bwt": "bwt",
    "pypgx/pypgx_grch38.dict": "align dict",
    "pharmcat/reference.fna.bgz": "pharmcat fasta",
    "pharmcat/reference.fna.bgz.gzi": "gzi",
    "pharmcat/pharmcat_positions.vcf": "positions",
    "chain/hg19ToHg38.over.chain.gz": "chain",
    "chain/hg38ToHg19.over.chain.gz": "reverse chain",
    "ref_cache/ab/cd/abcdef": "a cached sequence",
    "annotation/manifest.json": "{}",
}


def _old_tree(top: Path) -> Path:
    for rel, text in OLD_TREE.items():
        (top / rel).parent.mkdir(parents=True, exist_ok=True)
        (top / rel).write_text(text)
    (top / "grch38").mkdir()
    (top / "grch38" / "Homo_sapiens_assembly38.fasta").symlink_to(
        "../hg38/Homo_sapiens_assembly38.fasta"
    )
    return top


def test_an_old_tree_moves_and_every_old_name_still_reads(tmp_path):
    top = _old_tree(tmp_path)
    report = layout.migrate(top)
    assert report["kept"] == []
    expect = {
        "GRCh38/ucsc/hg38.fasta": "hg38",
        "GRCh38/ucsc/hg38.fasta.fai": "hg38 fai",
        "GRCh38/ucsc/hg38.dict": "hg38 dict",
        "GRCh37/ucsc/hg19.fasta": "hg19",
        "GRCh37/1000g/human_g1k_v37.fasta": "b37",
        "GRCh38/align/grch38_align.fasta": "align",
        "GRCh38/align/grch38_align.fasta.img": "img",
        "GRCh38/align/grch38_align.dict": "align dict",
        "GRCh38/pharmcat/reference.fna.bgz": "pharmcat fasta",
        "liftover/hg38ToHg19.over.chain.gz": "reverse chain",
        "cram-cache/ab/cd/abcdef": "a cached sequence",
        "pharmcat/pharmcat_positions.vcf": "positions",
        "annotation/manifest.json": "{}",
    }
    for rel, text in expect.items():
        assert (top / rel).read_text() == text, rel
        assert not (top / rel).is_symlink(), rel
    # An earlier release reads the old names, through relative links.
    for rel, text in OLD_TREE.items():
        assert (top / rel).read_text() == text, rel
    assert os.readlink(top / "hg38" / "Homo_sapiens_assembly38.fasta") == (
        "../GRCh38/ucsc/hg38.fasta"
    )
    assert (top / "grch38" / "Homo_sapiens_assembly38.fasta").read_text() == "hg38"


def test_a_second_run_changes_nothing(tmp_path):
    top = _old_tree(tmp_path)
    layout.migrate(top)
    before = sorted(str(p.relative_to(top)) for p in top.rglob("*"))
    assert layout.migrate(top) == {"moved": [], "kept": []}
    assert sorted(str(p.relative_to(top)) for p in top.rglob("*")) == before


def test_a_different_file_at_the_new_place_is_not_overwritten(tmp_path):
    top = _old_tree(tmp_path)
    (top / "GRCh38" / "ucsc").mkdir(parents=True)
    (top / "GRCh38" / "ucsc" / "hg38.fasta").write_text("something else")
    report = layout.migrate(top)
    assert (top / "GRCh38" / "ucsc" / "hg38.fasta").read_text() == "something else"
    assert (top / "hg38" / "Homo_sapiens_assembly38.fasta").read_text() == "hg38"
    assert not (top / "hg38" / "Homo_sapiens_assembly38.fasta").is_symlink()
    assert any(
        k.startswith("hg38/Homo_sapiens_assembly38.fasta:") for k in report["kept"]
    )


def test_a_hard_link_already_in_place_becomes_a_link(tmp_path):
    top = _old_tree(tmp_path)
    new = top / "GRCh38" / "ucsc" / "hg38.fasta"
    new.parent.mkdir(parents=True)
    os.link(top / "hg38" / "Homo_sapiens_assembly38.fasta", new)
    layout.migrate(top)
    assert (top / "hg38" / "Homo_sapiens_assembly38.fasta").is_symlink()
    assert new.read_text() == "hg38"


def test_a_link_at_the_new_place_back_to_the_old_file_keeps_the_file(tmp_path):
    """samefile follows links: with the new name linked to the old file by hand, the
    'same file' branch unlinked the old name, the only real one, and left two names
    pointing at each other."""
    top = _old_tree(tmp_path)
    new = top / "GRCh38/ucsc/hg38.fasta"
    new.parent.mkdir(parents=True)
    new.symlink_to("../../hg38/Homo_sapiens_assembly38.fasta")

    report = layout.migrate(top)

    assert (top / "hg38/Homo_sapiens_assembly38.fasta").read_text() == "hg38"
    assert new.read_text() == "hg38"
    assert any("hg38/Homo_sapiens_assembly38.fasta" in k for k in report["kept"])


def test_a_folder_already_at_its_new_place_is_left_and_the_rest_moves(tmp_path):
    top = _old_tree(tmp_path)
    (top / "cram-cache").mkdir()
    report = layout.migrate(top)
    assert (top / "ref_cache/ab/cd/abcdef").read_text() == "a cached sequence"
    assert (top / "GRCh38/ucsc/hg38.fasta").read_text() == "hg38"
    assert any(k.startswith("ref_cache") for k in report["kept"])


def test_a_filesystem_without_links_still_moves_every_file(tmp_path, monkeypatch):
    """Windows installs bind-mount reference/ from NTFS, where a link may not be
    creatable. One failed link stopped the whole move after its rename, and every file
    not yet moved was then downloaded again to its new place."""
    top = _old_tree(tmp_path)

    def refuse(self, target, target_is_directory=False):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(Path, "symlink_to", refuse)
    report = layout.migrate(top)

    assert (top / "GRCh38/ucsc/hg38.fasta").read_text() == "hg38"
    assert (top / "liftover/hg38ToHg19.over.chain.gz").read_text() == "reverse chain"
    assert (top / "cram-cache/ab/cd/abcdef").read_text() == "a cached sequence"
    assert not (top / "hg38/Homo_sapiens_assembly38.fasta").exists()
    assert report["moved"] and all("no link" in line for line in report["moved"])


def test_a_file_that_cannot_be_moved_leaves_the_rest_moving(tmp_path, monkeypatch):
    top = _old_tree(tmp_path)
    real = os.rename

    def busy(src, dst):
        if str(src).endswith("ucsc.hg19.fasta"):
            raise OSError(16, "Device or resource busy")
        real(src, dst)

    monkeypatch.setattr(layout.os, "rename", busy)
    report = layout.migrate(top)

    assert (top / "hg19/ucsc.hg19.fasta").read_text() == "hg19"
    assert not (top / "GRCh37/ucsc/hg19.fasta").exists()
    assert (top / "GRCh38/ucsc/hg38.fasta").read_text() == "hg38"
    assert any(
        "hg19/ucsc.hg19.fasta" in line and "busy" in line for line in report["kept"]
    )


def test_a_fresh_tree_is_left_alone(tmp_path):
    assert layout.migrate(tmp_path) == {"moved": [], "kept": []}
    assert list(tmp_path.iterdir()) == []


def test_every_entry_is_complete_and_inside_the_tree():
    for key, spec in layout.entries().items():
        assert spec["path"] and not spec["path"].startswith("/"), key
        assert ".." not in Path(spec["path"]).parts, key
        assert spec["what"] and spec["readers"], key
        url = spec.get("source", {}).get("url")
        if url:
            assert url.startswith(("http://", "https://")), key
            assert layout.sha256(key, "3.5.1"), f"{key} is downloaded without a pin"


def test_each_build_has_its_own_folder():
    """A file of one build sits under that build's folder; nothing else does."""
    for key, spec in layout.entries().items():
        top = spec["path"].split("/")[0]
        if spec.get("build"):
            assert top == spec["build"] or top.startswith("cram-cache"), key
        else:
            assert not re.fullmatch(r"GRCh\d+", top), key


def test_the_readme_advises_deleting_nothing():
    """It listed pharmcat/ (which holds the live position list) and grch37/, grch38/
    (the same folders as GRCh37/, GRCh38/ on a case-insensitive mount) as removable."""
    (links,) = [
        line for line in layout.readme().splitlines() if line.startswith("Links")
    ]
    assert "delete" not in links.lower() and "remove" not in links.lower()


def test_the_readme_names_every_path():
    text = layout.readme()
    for spec in layout.entries().values():
        assert f"`{spec['path']}`" in text


def test_the_manifest_is_valid_json_with_one_layout_version():
    data = json.loads((REPO / "config" / "references.json").read_text())
    assert data["layout"] == 1 and data["entries"]


@pytest.mark.parametrize("key", ["hg38", "pharmcat_positions", "cram_cache"])
def test_path_resolves_under_the_given_root(key, tmp_path):
    assert layout.path(key, tmp_path) == tmp_path / layout.relpath(key)


#: Files the genome downloader keeps at the top of the tree, which are not references.
TREE_FILES = {"download_status.json", ".download_complete", "README.md"}
#: Where code that runs names paths: the app, the services, the pipeline, scripts, compose.
CODE = ("app", "docker", "pipelines", "scripts")
CODE_SUFFIXES = {".py", ".sh", ".nf", ".hcl", ".yml", ".yaml", ".ps1"}
#: A container path (/reference/...), a host one (./reference/...), or a string that
#: starts with reference/. Not "technical/reference/" in a URL, nor prose like
#: "reference/variant".
REFERENCE_PATH = re.compile(
    r"(?:(?<![\w./-])/reference/|\./reference/|[\"']reference/)([A-Za-z0-9_.-]*[A-Za-z0-9_-])"
)


def _code_files():
    for top in CODE:
        for path in (REPO / top).rglob("*"):
            if (
                path.suffix in CODE_SUFFIXES
                and path.is_file()
                and "vendor" not in path.parts
            ):
                yield path
    for name in ("compose.yml", "compose.e2e.yml", ".github/workflows/ci.yml"):
        yield REPO / name


def test_code_names_no_path_outside_the_manifest():
    """A path under reference/ written into code starts at a folder the manifest owns.

    0.4.7's names (hg38/, pypgx/, chain/, ref_cache/ ...) were spread over five
    services, five scripts and compose.yml; the manifest replaced them, and this keeps
    them gone. A former folder is caught however the root is spelled: `reference/hg38`,
    `{reference}/ref_cache`, `${REFERENCE}/chain`.
    """
    entries = layout.entries().values()
    owned = {spec["path"].split("/")[0] for spec in entries}
    allowed = owned | TREE_FILES
    former = {
        was.split("/")[0] for spec in entries for was in spec.get("was", [])
    } - owned
    after_a_root = re.compile(
        r"(?:\}|reference)/(" + "|".join(sorted(map(re.escape, former))) + r")/"
    )
    found = []
    for path in _code_files():
        if path.name == "reference_layout.py":
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            tops = [t for t in REFERENCE_PATH.findall(line) if t not in allowed]
            tops += after_a_root.findall(line)
            found += [f"{path.relative_to(REPO)}:{number}: {top}/" for top in tops]
    assert not found, "paths the manifest does not own:\n" + "\n".join(found)


def test_compose_reads_the_cram_cache_the_manifest_names():
    text = (REPO / "compose.yml").read_text(encoding="utf-8")
    ref_paths = set(re.findall(r"REF_PATH=(\S+)", text))
    assert ref_paths == {f"/reference/{layout.relpath('cram_cache')}/%2s/%2s/%s"}


def test_every_image_that_reads_references_carries_the_manifest():
    readers = {r for spec in layout.entries().values() for r in spec["readers"]}
    dockerfiles = {
        "genome-downloader": "docker/genome-downloader/Dockerfile.downloader",
        "gatk-api": "docker/gatk-api/Dockerfile.gatk-api",
        "pypgx": "docker/pypgx/Dockerfile.pypgx",
        "mtdna": "docker/mtdna-server-2/Dockerfile",
        "pharmcat": "docker/pharmcat/Dockerfile",
    }
    # zarohla reads only the CRAM cache, through REF_PATH (compose.yml); the app runs
    # the checkout, whose config/ it reads.
    assert readers - set(dockerfiles) == {"zarohla", "app"}
    for service, dockerfile in dockerfiles.items():
        text = (REPO / dockerfile).read_text(encoding="utf-8")
        assert (
            "COPY app/utils/reference_layout.py config/references.json /job-client/"
            in text
        ), service
