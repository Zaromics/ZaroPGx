"""Where everything under reference/ lives, read from config/references.json.

The manifest is the one place a path under reference/ is written: each service asks
for an entry by its key (``path("hg38")``) instead of keeping its own table. The images
copy this module and the manifest into /job-client/ (they share it the way they share
job_client.py); the app and the tests read the manifest from the checkout's config/.

``migrate`` moves a tree laid out the way 0.4.7 and earlier laid it out (hg38/, pypgx/,
chain/, ref_cache/ ...) into the manifest's layout. The genome downloader runs it once
at startup. It only renames: everything is under one mount, so a move is instant and
nothing is copied. A file whose new place already holds a different file is left where
it is and named, never overwritten. Each old name keeps a relative link to the new one,
so an earlier release started on this tree still finds its files.
"""

from __future__ import annotations

import errno
import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Optional

_HERE = Path(__file__).resolve()


def manifest_path() -> Path:
    """Beside this module in an image; else the checkout's config/references.json."""
    beside = _HERE.with_name("references.json")
    if beside.exists():
        return beside
    return _HERE.parents[2] / "config" / "references.json"


@lru_cache(maxsize=1)
def manifest() -> Dict:
    with open(manifest_path(), encoding="utf-8") as handle:
        return json.load(handle)


def entries() -> Dict[str, Dict]:
    return manifest()["entries"]


def entry(key: str) -> Dict:
    try:
        return entries()[key]
    except KeyError:
        raise KeyError(f"{key!r} is not in {manifest_path()}") from None


def root() -> Path:
    """The reference tree: REFERENCE_DIR, else /reference, else the checkout's."""
    explicit = os.environ.get("REFERENCE_DIR")
    if explicit:
        return Path(explicit)
    if Path("/reference").is_dir():
        return Path("/reference")
    return _HERE.parents[2] / "reference"


def relpath(key: str) -> str:
    return entry(key)["path"]


def path(key: str, base: Optional[os.PathLike] = None) -> Path:
    """The entry's file or directory under the reference tree."""
    return Path(base if base is not None else root()) / relpath(key)


def _expand(template: str, main: str) -> str:
    stem = main[: -len(Path(main).suffix)] if Path(main).suffix else main
    return template.format(path=main, stem=stem)


def companions(key: str, base: Optional[os.PathLike] = None) -> List[Path]:
    """The files that travel with the entry's main file (index, dictionary, ...)."""
    main = relpath(key)
    top = Path(base if base is not None else root())
    return [top / _expand(t, main) for t in entry(key).get("companions", [])]


def source_url(key: str, pharmcat: Optional[str] = None) -> Optional[str]:
    url = entry(key).get("source", {}).get("url")
    return url.format(pharmcat=pharmcat) if url and pharmcat else url


def sha256(key: str, pharmcat: Optional[str] = None) -> Optional[str]:
    """The pinned SHA-256; for a file pinned per PharmCAT release, that release's."""
    source = entry(key).get("source", {})
    if "sha256_by_pharmcat" in source:
        return source["sha256_by_pharmcat"].get(pharmcat or "")
    return source.get("sha256")


def pins_by_pharmcat(key: str) -> Dict[str, str]:
    return dict(entry(key).get("source", {}).get("sha256_by_pharmcat", {}))


def _moves(key: str, base: Path) -> List[tuple]:
    """(old, new) pairs for every place the entry used to be, companions included."""
    spec = entry(key)
    new_main = spec["path"]
    pairs = []
    for old_main in spec.get("was", []):
        pairs.append((base / old_main, base / new_main))
        for template in spec.get("companions", []):
            pairs.append(
                (base / _expand(template, old_main), base / _expand(template, new_main))
            )
    return pairs


def migrate(base: Optional[os.PathLike] = None) -> Dict[str, List[str]]:
    """Move an old-layout tree into the manifest's. Safe to run on every start.

    Returns what it did: "moved" and "kept" (a different file already at the new
    place, or the old one on another filesystem; both left untouched).
    """
    top = Path(base if base is not None else root())
    report: Dict[str, List[str]] = {"moved": [], "kept": []}
    for key in entries():
        for old, new in _moves(key, top):
            if old.is_symlink() or not old.exists():
                continue  # already moved (the link left behind), or never there
            rel_old, rel_new = old.relative_to(top), new.relative_to(top)
            if new.exists() or new.is_symlink():
                # A hard link already there (the same inode under both names). Not a
                # symbolic link, which samefile follows: one back to the old name would
                # have the only real copy unlinked.
                if (
                    old.is_file()
                    and not new.is_symlink()
                    and new.is_file()
                    and os.path.samefile(old, new)
                ):
                    old.unlink()
                    report["moved"].append(
                        f"{rel_old} -> {rel_new} (the same file)" + _link(old, new)
                    )
                else:
                    report["kept"].append(f"{rel_old}: {rel_new} already holds another")
                continue
            # One file at a time: a file that cannot move is left and named, and the
            # rest still move. Stopping instead would leave every file after it at its
            # old name, where the services no longer look, to be downloaded again.
            try:
                new.parent.mkdir(parents=True, exist_ok=True)
                os.rename(old, new)
            except OSError as exc:
                why = (
                    "on another filesystem"
                    if exc.errno == errno.EXDEV
                    else exc.strerror or str(exc)
                )
                report["kept"].append(f"{rel_old}: {why}; move it to {rel_new} by hand")
                continue
            report["moved"].append(f"{rel_old} -> {rel_new}" + _link(old, new))
    return report


def _link(old: Path, new: Path) -> str:
    """A relative link at the old name, so a release before this layout still finds
    the file. Some filesystems refuse links (an NTFS bind mount may); the move stands,
    and only that rollback is lost, which the returned note says."""
    try:
        old.symlink_to(os.path.relpath(new, old.parent))
        return ""
    except OSError as exc:
        return f" (no link left at the old name: {exc.strerror or exc})"


def readme() -> str:
    """reference/README.md, written by the genome downloader from the manifest."""
    lines = [
        "# reference/",
        "",
        "Written by the genome downloader from config/references.json; edits here are",
        "replaced. Each build's files are under its own folder; the rest spans builds.",
        "",
        "| Path | What it is | Read by |",
        "|---|---|---|",
    ]
    for spec in entries().values():
        lines.append(
            f"| `{spec['path']}` | {spec['what']} | {', '.join(spec.get('readers', []))} |"
        )
    olds = sorted(
        {w.split("/")[0] for spec in entries().values() for w in spec.get("was", [])}
    )
    lines += [
        "",
        "Links under "
        + ", ".join(f"`{o}/`" for o in olds)
        + " and `grch38/` are the names 0.4.7 and earlier used. They point here, so an"
        " earlier release still finds its files. Delete them once no release before"
        " 0.4.8 will run on this folder.",
        "",
    ]
    return "\n".join(lines)
