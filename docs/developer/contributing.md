---
title: Contributing
---

# Contributing

## Branches and pull requests

- One branch per concern, based on `main`, so each change can be reviewed and merged on its
  own. Name it `<type>/<short-description>`: `fix/`, `feat/`, `chore/`, `test/`, `ci/`,
  `doc/`. (Not `docs/`: the repository has a branch named `docs`, and Git cannot also have
  `docs/...`.)
- A change that depends on another goes on a branch built on that one, and its pull request
  says so; merge them in order.
- A pull request needs CI green: lint, tests and the end-to-end VCF lane
  ({doc}`testing`).
- `scripts/outgoing.py` lists the branches in a clone that have not gone out: those not
  on GitHub that would change `main`, those with commits not yet pushed, and those pushed
  but not merged, each with the branch it is stacked on. A squash-merged branch counts as
  merged. `--all` lists the merged ones too.

## Commits

The subject is `type(scope): what changed`, in the imperative, e.g.
`fix(report): label VKORC1, F2 and F5 reference calls as CYP4F2's`. Types in use: `fix`,
`feat`, `docs`, `doc`, `chore`, `test`, `refactor`, `style`, `ci`, `perf`.

The body says why: what was wrong, how it showed, what the change does, and how you checked
it. A reviewer should not need the conversation that produced it.

## Code

- Formatting is black and isort (profile black); flake8's gate must find no syntax
  errors, undefined names, duplicate dictionary keys or broken `%` and `.format` strings.
  Run the commands in {doc}`development-setup` before pushing.
- A fix should come with a test that fails without it.
- Tests run against PostgreSQL ({doc}`testing`). Use the public fixtures in `test_data/`;
  never commit a real person's genotypes, sample identifiers or file names.
- Configuration is read with `os.getenv` or `app.utils.env.env_flag`. Document a new
  variable in `.env.example` and in {doc}`../user/configuration`.
- A schema change needs both the fresh schema and a migration
  ({doc}`development-setup`).

## Upgrading PharmCAT

PharmCAT's version is written in `compose.yml` (the pharmcat build argument and three services' `PHARMCAT_VERSION`) and in `docker-bake.hcl`. Several
things in the repository were read from one PharmCAT version and are checked against it:

- `tests/test_tier1_names_track_pharmcat.py` and `tests/test_getrm_allele_snapshot.py`
  fail until the AMP Tier 1 allele names (`app/pharmcat/amp_tier1.py`) and the scorer's
  allele list (`scripts/getrm/pharmcat_alleles.tsv`) have been re-read from the new jar.
- `scripts/pharmcat_vs_cpic.py --image <new pharmcat image>` compares the phenotype
  PharmCAT's data assigns each diplotype with CPIC's current tables, and names alleles
  CPIC defines that PharmCAT does not. PharmCAT 3.4.0 differs on 38 TPMT diplotypes: a
  no-function allele with `*8` is Possible Intermediate Metabolizer in its data and
  Intermediate Metabolizer since CPIC's May 2026 correction (same recommendations).
  PharmCAT 3.5.1 differs on none. It defines NAT2 `*76` but has no phenotype for it, so
  the script lists `*76` as CPIC's only.
- `scripts/build_medication_recommendation_codes.py <new jar>` lists the recommendation
  sentences the new jar has that `config/medication_recommendation_codes.json` has no row
  for, and rows whose sentence left the jar. A new sentence is uncoded until the owner
  reviews it; change the table's `pharmcat_version` and `decisions_sha256` only then.

## Releases

The version is set in `pyproject.toml`. It is also stamped into the image tags, the `.env`
templates, the bootstrap and start scripts, `compose.yml`, `docker-bake.hcl` and a few
service wrappers; `git grep -n -F <old version>` lists them. Add the release's upgrade
notes to `UPGRADING.md`.

### Cutting a release

The version bump is a pull request like any other. The rest is `scripts/release.py`, run
from a checkout of `main` at the bump's merge, in three steps. The images that go out are
the ones that were run: they are built once, and publishing pushes those images rather
than building again.

**1. Build the candidate:**

```bash
scripts/release.py candidate
```

It builds all eight images from the commit checked out, in a worktree of its own, tagged
with the release's version: the seven bake targets, and `mtdna`, which is not a bake
target (`docker-bake.hcl` says why). Nothing is pushed. It refuses a commit that is not
on `origin/main`, and a version already published. Before building, it runs the version
check the Release check runs, so a bump that missed a file stops there. Afterwards,
`scripts/verify_image_contents.py` checks that each image carries the files changed since
the previous tag, and each image's ID is recorded in `.release/<version>.json`.

**2. Run it.** `compose.yml` at that commit names the candidate's tags, so a checkout
moved to it runs them as they are:

```bash
git checkout <the candidate's commit>
docker compose up -d
```

`docker compose up -d`, not `start-docker.sh`: that pulls first, and the candidate is not
on the registry. Use it as the release will be used. If something needs fixing, fix it on
`main` and build a new candidate; only the latest is ever published.

**3. Publish it:**

```bash
scripts/release.py publish --dry-run    # the checks, and what would change
scripts/release.py publish
```

It refuses if the checkout has moved off the candidate's commit or any image's ID is not
the one recorded, which is what a rebuild or a retag since leaves. Then it tags the
commit `v<version>` (annotated) and pushes the tag, waits for the **Release check**
workflow, which fails a tag that is not annotated, not on `main` or names another
version, and pushes the images. Last, it reads each tag back from the registry and
requires the digest of the image that was pushed. `scripts/release.py status` shows
where each image stands.

`publish --registry localhost:5000` rehearses the push against a registry of your own,
without tagging anything.

Then create the GitHub release against the tag, with the notes that went into
`UPGRADING.md`. To upgrade a production install, `scripts/release.py production` writes
an upgrade script from `.release/production.sh.tmpl`, a template you keep outside the
repository, filling in the version, the commit and the registry digests that install
must pull.

### Updating an installation

Move its checkout to the new release's tag (`compose.yml` there names the new images),
then:

```bash
docker compose pull && docker compose up -d
```

**Pull before `up`, in that order.** A service that starts at the old tag can read newer
reference data as stale and rebuild it backwards: a pre-0.4.2 genome-downloader meeting a
version 3 annotation bundle rebuilds it down to version 2, and the new image then has to
build it again — about a gigabyte of downloads to arrive where it started.

Check that no job is in flight first: the update restarts `nextflow`, which keeps its runs
in memory, and a job whose run it loses fails:

```bash
docker compose exec -T db psql -U "$(grep ^DB_USER= .env | cut -d= -f2-)" \
  -d "$(grep ^DB_NAME= .env | cut -d= -f2-)" \
  -tAc "select count(*) from jobs where status in ('pending','running','processing')"
```

An update that reaches an installation other people use is worth scripting rather than
typing, and the script is worth making refuse to run: a dirty checkout, a job in flight, an
upload that arrived in the last few minutes. Have it **compare the digest of each image it
pulled against what the registry published** for that tag, and take the pulled digest from
`RepoDigests` in `docker image inspect` — that is the manifest-list digest `docker pull`
records. It is not what the first entry of `docker manifest inspect -v` gives, which is a
per-platform sub-manifest: a real digest, a different string, and comparing the two reports
a mismatch on a correctly published image.

Rolling back is the tag before it:

```bash
git checkout v<previous> && docker compose up -d
```

Read `UPGRADING.md` first for a schema or data migration, which decides whether the previous
release can read the current database at all.
