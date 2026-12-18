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

## Commits

The subject is `type(scope): what changed`, in the imperative, e.g.
`fix(report): label VKORC1, F2 and F5 reference calls as CYP4F2's`. Types in use: `fix`,
`feat`, `docs`, `chore`, `test`, `refactor`, `style`, `ci`, `perf`.

The body says why: what was wrong, how it showed, what the change does, and how you checked
it. A reviewer should not need the conversation that produced it.

## Code

- Formatting is black and isort (profile black); flake8 must find no syntax errors or
  undefined names. Run the commands in {doc}`development-setup` before pushing.
- A fix should come with a test that fails without it.
- Tests run against PostgreSQL ({doc}`testing`). Use the public fixtures in `test_data/`;
  never commit a real person's genotypes, sample identifiers or file names.
- Configuration is read with `os.getenv` or `app.utils.env.env_flag`. Document a new
  variable in `.env.example` and in {doc}`../user/configuration`.
- A schema change needs both the fresh schema and a migration
  ({doc}`development-setup`).

## Upgrading PharmCAT

PharmCAT's version is `PHARMCAT_VERSION` in `compose.yml` and `docker-bake.hcl`. Several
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

## Releases

The version is set in `pyproject.toml`. It is also stamped into the image tags, the `.env`
templates, the bootstrap and start scripts, `compose.yml`, `docker-bake.hcl` and a few
service wrappers; `git grep -n -F <old version>` lists them. Add the release's upgrade
notes to `UPGRADING.md`.

### Cutting a release

The version bump is a pull request like any other. Everything below happens once it is on
`main`.

**1. Confirm the merge by ancestry, not by the pull request's state.** A pull request based
on another branch rather than on `main` reports `MERGED` once it has gone into that branch,
which may itself still be behind:

```bash
git merge-base --is-ancestor \
  "$(gh pr view <number> --json mergeCommit --jq .mergeCommit.oid)" origin/main
```

**2. Tag it, annotated:**

```bash
git tag -a v<version> -m "ZaroPGx <version>"
git push origin v<version>
```

Pushing the tag runs the **Release check** workflow (`.github/workflows/release-check.yml`).
It fails if the tag is not annotated, is not on `main`, or names a version other than the
one `pyproject.toml` and the other version declarations give. Wait for it to pass before
building: every image is built from this tag.

**3. Build and push the bake targets together, from a tree that is on the tag.** Every
target's build context is the repository root, so a release is only as correct as the tree
it is built in; a second working tree is the straightforward way to be sure of that. Pass
`-f docker-bake.hcl` there — bake reads `compose.yml` as well by default, which wants
`.env` values a fresh tree does not have. The default group covers app, pharmcat, nextflow,
pypgx, gatk-api, genome-downloader and zarohla:

```bash
git worktree add --detach ../zaropgx-v<version> v<version>
cd ../zaropgx-v<version>
ZAROPGX_TAG=<version> ZAROPGX_COMMIT=$(git rev-parse HEAD) \
  docker buildx bake -f docker-bake.hcl --push
```

**`ZAROPGX_COMMIT` is not optional.** Without it the app image is stamped
`"commit": "unknown"`, and a container cannot then say whether the code it serves is the
code it was built with. 0.4.4 was released without it: every install's `Platform:` line
read `0.4.4+<commit>`, which is the page's way of saying *this container is serving code
its image was not built from* -- said to every reader, on every install, falsely. The
word `unknown` is also a string, so the comparison ran rather than abstaining; that half
is fixed in `build_identity._known`, but a release still has to record the commit for
the line to mean anything at all.

**4. Publish `mtdna` by hand, from that same tree.** It is deliberately not a bake target
— its base image is 2.3 GB to pull and 7.2 GB unpacked, enough to exhaust a GitHub Actions
runner's disk, and the reason is written at the top of `docker-bake.hcl` — but it is still
part of the release.
Its context is the whole repository and it copies four files out of `app/`
(`utils/liftover_chain.py`, `utils/job_client.py`, `utils/shared_input.py` and `mtdna/`),
so a build run in a tree still on the previous release ships those files at their previous
contents inside a correctly tagged image. The tag, the push and step 5's registry check are
all satisfied either way, and being the one target outside the bake it is outside the
bake's context handling too, so nothing else here catches it.

```bash
docker build --platform linux/amd64 -f docker/mtdna-server-2/Dockerfile \
  -t zaromicsresearch/zaropgx-mtdna:<version> .
docker push zaromicsresearch/zaropgx-mtdna:<version>
```

`--platform linux/amd64` for the same reason the bake targets carry it: the image goes
out under a tag every install pulls as `linux/amd64`, whatever this machine is.
`docker build` rather than `docker compose build`: compose takes its project name and its
`.env` from the directory it runs in, which is not what a second working tree holds.

Then read back something the release changed, from inside the image that was pushed:

```bash
docker run --rm --entrypoint grep zaromicsresearch/zaropgx-mtdna:<version> \
  -c <a symbol this release touched> /job-client/liftover_chain.py
```

**5. Check all eight images are on the registry** — the seven baked ones plus `mtdna` —
before anything updates against the new tag:

```bash
for i in app pharmcat nextflow pypgx gatk-api genome-downloader zarohla mtdna; do
  printf '  %-20s ' "$i"
  docker manifest inspect "zaromicsresearch/zaropgx-$i:<version>" >/dev/null 2>&1 \
    && echo ok || echo MISSING
done
```

**6. Create the GitHub release** against the tag, with the notes that went into
`UPGRADING.md`.

### Updating an installation

Set `ZAROPGX_TAG` in that installation's `.env` to the new version, then:

```bash
docker compose pull && docker compose up -d
```

**Pull before `up`, in that order.** A service that starts at the old tag can read newer
reference data as stale and rebuild it backwards: a pre-0.4.2 genome-downloader meeting a
version 3 annotation bundle rebuilds it down to version 2, and the new image then has to
build it again — about a gigabyte of downloads to arrive where it started.

Check that no job is in flight first, because restarting the app loses the one it is
running:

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

Rolling back is the tag before it, with `ZAROPGX_TAG` put back as well:

```bash
git checkout v<previous> && docker compose up -d
```

Read `UPGRADING.md` first for a schema or data migration, which decides whether the previous
release can read the current database at all.
