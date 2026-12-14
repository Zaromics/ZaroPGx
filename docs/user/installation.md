---
title: Installation
---

# Installation

## Requirements

- **Linux**, with Docker Engine; or **Windows 10 22H2 / 11** with WSL 2 (2.1.5 or later) and
  either Docker Desktop or Docker Engine inside WSL; or **macOS** with Docker Desktop.
- Docker Compose v2.24 or later, and Git.
- An x86-64 machine, or one that can emulate it: the published images are `linux/amd64`
  only. On Apple Silicon, turn on Rosetta emulation in Docker Desktop.
- Hardware, minimum (limited function): 4 CPU cores, 16 GB RAM, 100 GB storage. Acceptable
  (full function): 8 CPU cores, 32-64 GB RAM, 1 TB NVMe SSD storage. Preferred (fast, full
  function): 16 CPU cores, 128 GB ECC RAM, 2 TB NVMe SSD storage.
- Disk: about 10 GB of reference genomes (UCSC hg19 and hg38 and GRCh37, uncompressed, and
  PharmCAT's GRCh38), 5.3 GB for the CRAM reference cache plus 3.2 GB more while it is
  built, the images, and room for your inputs and reports. The FASTQ lane needs another
  8-9 GB for its index, and about 9 times the FASTQ's size free while it aligns.
- A network connection for the first start, which pulls the images and downloads the
  reference data.

## One-command setup

Linux, macOS or WSL:

```bash
curl -fsSL https://raw.githubusercontent.com/Zaromics/ZaroPGx/main/bootstrap.sh | bash
```

Windows (PowerShell):

```powershell
iwr -useb https://raw.githubusercontent.com/Zaromics/ZaroPGx/main/bootstrap.ps1 | iex
```

The script checks for Git, Docker and Compose and offers to install what is missing (apt,
dnf, yum, zypper, pacman, apk, winget or Chocolatey; on macOS it installs Git only). It
clones the repository into `./ZaroPGx`, checks out the release tag it names, and runs
`start-docker.sh --auto-local`, which:

1. copies `.env.local` to `.env`;
2. generates `SECRET_KEY` and `DB_PASSWORD`;
3. creates `data/` and gives the services that need it write access;
4. pulls the images and starts the stack.

On an install that is running, `start-docker.sh` and `start-docker.ps1` first ask the app
whether a job is running or an upload is still arriving, and stop there if one is, since a
restart would fail it: run them again when it has finished, or with `--force` (`-Force`)
to restart anyway. An update with `bootstrap.sh --update` does the same.

Installing Docker may need you to log out and in again, and installing WSL a reboot. Run
the same command again afterwards. You can read the scripts first:
[bootstrap.sh](https://github.com/Zaromics/ZaroPGx/blob/main/bootstrap.sh),
[bootstrap.ps1](https://github.com/Zaromics/ZaroPGx/blob/main/bootstrap.ps1).

## Manual setup

```bash
git clone https://github.com/Zaromics/ZaroPGx.git
cd ZaroPGx
cp .env.local .env
./start-docker.sh          # Windows without WSL: .\start-docker.ps1
```

The three templates differ in a few values (all bind the app to `127.0.0.1:8765`):

| | `.env.local` | `.env.production` | `.env.example` |
|---|---|---|---|
| `LOG_LEVEL` | `DEBUG` | `INFO` | `DEBUG` |
| `PHARMCAT_LOG_LEVEL` | `DEBUG` | `INFO` | `DEBUG` |
| `ZAROPGX_DEV_MODE` | `true` | `false` | `true` |
| `PYPGX_MEMORY_LIMIT` | `7G` | `12G` | `12G` |
| `NETWORK_SUBNET` | `172.20.0.0/16` | `172.28.0.0/16` | `172.20.0.0/16` |

`.env.example` explains each setting inline and has a few that the other two leave at
their defaults. See {doc}`configuration`.

To run Compose yourself instead of `start-docker.sh`, set `DB_PASSWORD` and `SECRET_KEY` in
`.env` first: the templates ship them blank, and Compose and the app refuse to start without
them. Do not change `DB_PASSWORD` once the database volume exists.

```bash
docker compose pull
docker compose up -d
```

To build the images from source, `docker compose up -d --build`. They are still built for
`linux/amd64`.

## First start

PharmCAT downloads its GRCh38 reference data (about 8-15 minutes), and the genome
downloader stages the reference genomes (3.7 GB of downloads) and then builds the CRAM
reference cache (another 3.2 GB). The app waits for PharmCAT to be healthy before it starts,
not for the genome downloader. **Run Demo** works once the downloader has finished: its
input is a CRAM that decodes only against the cache, and until then the page says so. To
see where the downloader is, `docker compose logs genome-downloader`, or
`curl http://127.0.0.1:5050/status`: Run Demo needs
`genomes.ref_cache_1kg_analysis_set.status` to be `ready`.

Then:

- the app: `http://localhost:8765`
- this documentation: `http://localhost:8765/docs`
- the API reference: `http://localhost:8765/api/docs`

To analyze FASTQ files, build the alignment index once, after the reference genomes are
staged: `./scripts/build-align-index.sh` (about an hour).

## Who can reach it

The app listens on `127.0.0.1:8765`: this machine only.

To run it on one machine and use it from others on your network (a desktop or home server
reached from a laptop, say), set `BIND_ADDRESS=0.0.0.0:8765` and run `docker compose up -d`;
then open `http://<that machine's address>:8765`. This is a supported way to run it. With
the default `ZAROPGX_AUTH_MODE=open` there is no password, so anyone who can reach the port
can upload data and read every report: on a network you do not fully trust, turn on the
shared password ({doc}`configuration`). To serve it beyond your network, see
{doc}`deployment`.

An install made before this default keeps the `BIND_ADDRESS` in its `.env`; check it.

The other services publish on `127.0.0.1` only (`INTERNAL_BIND_ADDRESS`) and do not
authenticate. Leave them there.

## Updating

Run the one-command setup again with `--update` (PowerShell: `-Update`), from the folder
that contains `ZaroPGx/`:

```bash
curl -fsSL https://raw.githubusercontent.com/Zaromics/ZaroPGx/main/bootstrap.sh | bash -s -- --update
```

It refuses to update a checkout whose tracked files have local changes; untracked files,
such as the services' rotated logs, do not count. On the next start, `start-docker.sh`
replaces `ZAROPGX_TAG` in `.env` with the new release when it names an older one (such as
`0.3.2`). A blank tag, `latest`, a newer release and any tag that is not a plain release
number (`0.4.0-rc1`, `v0.3.2`, a local build's) are left alone. Read `UPGRADING.md` in the
repository for what each release changes.

## Removing

```bash
docker compose down          # stop; keeps the database and downloaded data
docker compose down -v       # also deletes the database and PharmCAT's reference volume
```

Uploads and reports are under `data/`, reference genomes under `reference/`; delete their
contents to remove them.
