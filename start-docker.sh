#!/bin/bash
# Cross-platform Docker startup script
# Works in WSL and when run with bash from PowerShell
# For native PowerShell support, use start-docker.ps1 instead

# Parse command line arguments
AUTO_LOCAL=false
FORCE=false
while [[ "$#" -gt 0 ]]; do
    case $1 in
        --auto-local) AUTO_LOCAL=true ;;
        --force) FORCE=true ;;
        *) echo "Unknown parameter: $1"; exit 1 ;;
    esac
    shift
done

echo "Starting ZaroPGx with Docker Compose"
echo "======================================"

# Detect environment
if [[ "$OSTYPE" == "msys" ]] || [[ "$OSTYPE" == "cygwin" ]]; then
    echo "Detected: Windows environment"
elif [[ "$OSTYPE" == "darwin"* ]]; then
    echo "Detected: macOS"
elif [[ "$OSTYPE" == "linux-gnu"* ]] || [[ "$OSTYPE" == "linux-musl"* ]]; then
    echo "Detected: Linux or WSL environment"
else
    echo "Unknown environment: $OSTYPE"
    echo "   This start script supports Linux (glibc and musl), macOS, and Git Bash / Cygwin."
    exit 1
fi

# compose.yml names the project (`name: zaropgx`), and plain `docker compose` uses that.
# This script used to force COMPOSE_PROJECT_NAME=pgx, so on an install run both ways it
# created a second project beside the first: new empty pgx_* volumes, and a container
# name clash that left nothing running (found upgrading a v0.2.5 server to v0.3.2). An
# install that only ever ran this script has its data in pgx_* volumes; keep its name
# so they stay attached.
if docker volume inspect pgx_pgdata >/dev/null 2>&1 \
    && ! docker volume inspect zaropgx_pgdata >/dev/null 2>&1; then
    export COMPOSE_PROJECT_NAME=pgx
    echo "Keeping this install's original compose project name (pgx)"
fi

# Rewrite KEY=value in .env in place (create the line if missing).
_set_env_var() {
    local key="$1"
    local value="$2"
    local tmp
    tmp="$(mktemp)"
    if [[ -f ".env" ]] && grep -qE "^${key}=" ".env"; then
        # Avoid sed -i portability issues between GNU and BSD sed.
        awk -v k="$key" -v v="$value" '
            BEGIN { done = 0 }
            $0 ~ ("^" k "=") { print k "=" v; done = 1; next }
            { print }
            END { if (!done) print k "=" v }
        ' ".env" >"$tmp" && mv "$tmp" ".env"
    else
        printf '%s=%s\n' "$key" "$value" >>".env"
        rm -f "$tmp"
    fi
}

_env_value() {
    local key="$1"
    local line
    line="$(grep -E "^${key}=" ".env" 2>/dev/null | tail -n 1 || true)"
    printf '%s' "${line#"${key}"=}"
}

_is_secret_sentinel() {
    case "$1" in
        ""|change_me|change_me_in_production|supersecretkey|supersecretkey_for_development|test123)
            return 0
            ;;
        *)
            return 1
            ;;
    esac
}

_rand_hex() {
    local nbytes="$1"
    local hex=""
    if command -v openssl >/dev/null 2>&1; then
        hex="$(openssl rand -hex "$nbytes" 2>/dev/null || true)"
    fi
    if [[ -z "$hex" ]]; then
        hex="$(od -An -N"$nbytes" -tx1 /dev/urandom 2>/dev/null | tr -d ' \n' || true)"
    fi
    if [[ -z "$hex" ]]; then
        echo "ERROR: could not generate a secret (need openssl or od)." >&2
        exit 1
    fi
    printf '%s' "$hex"
}

_pgdata_volume_exists() {
    # compose.yml sets name: zaropgx; older start scripts also exported
    # COMPOSE_PROJECT_NAME=pgx. Check both so we never rotate an existing volume.
    docker volume inspect zaropgx_pgdata >/dev/null 2>&1 \
        || docker volume inspect pgx_pgdata >/dev/null 2>&1
}

_ensure_install_secrets() {
    if [[ ! -f ".env" ]]; then
        echo "ERROR: .env is required. DB_PASSWORD has no compose default."
        echo "   Re-run and pick a template, or: cp .env.local .env && ./start-docker.sh"
        exit 1
    fi

    local secret_key db_password
    secret_key="$(_env_value SECRET_KEY)"
    if _is_secret_sentinel "$secret_key"; then
        secret_key="$(_rand_hex 32)" || exit 1
        _set_env_var SECRET_KEY "$secret_key"
        echo "Generated a per-install SECRET_KEY in .env"
    fi

    db_password="$(_env_value DB_PASSWORD)"
    if _is_secret_sentinel "$db_password"; then
        if _pgdata_volume_exists; then
            echo "DB_PASSWORD in .env is empty or a known placeholder, but a Postgres"
            echo "   data volume already exists. Postgres only honours POSTGRES_PASSWORD on"
            echo "   first init, so this script will not rotate it (that would brick the stack)."
            echo "   Put the password that initialized the volume into .env, or rotate with:"
            echo "     docker compose exec -T db psql -U zaropgx_user -d zaropgx_db \\"
            echo "       -c \"ALTER USER zaropgx_user WITH PASSWORD '...';\""
            exit 1
        fi
        db_password="$(_rand_hex 24)" || exit 1
        _set_env_var DB_PASSWORD "$db_password"
        echo "Generated a per-install DB_PASSWORD in .env (fresh volume)"
    fi
}

# Check for .env file and create from template if needed
if [[ ! -f ".env" ]]; then
    if [[ "$AUTO_LOCAL" == "true" ]]; then
        # Auto-select .env.local for bootstrap one-command installation
        echo "Setting up local development environment..."
        env_source=".env.local"
    else
        # Interactive selection for manual installation
        echo "No .env file found. Choose a template:"
        echo "   1) .env.local      (Recommended for personal/home use)"
        echo "   2) .env.production (For web-facing deployment)"
        echo "   3) .env.example    (Complete configuration with documentation)"
        echo "   4) Abort           (compose now requires DB_PASSWORD in .env)"
        echo ""
        read -r -p "Select option [1-4]: " env_choice
        
        env_source=""
        case "$env_choice" in
            1) env_source=".env.local" ;;
            2) env_source=".env.production" ;;
            3) env_source=".env.example" ;;
            4) 
                echo "Aborted. Copy a template to .env, then re-run."
                exit 1
                ;;
            *) env_source=".env.local" ;;
        esac
    fi
    
    if [[ -n "$env_source" ]] && [[ -f "$env_source" ]]; then
        cp "$env_source" ".env"
        echo "Created .env from $env_source"
    elif [[ -n "$env_source" ]]; then
        echo "ERROR: $env_source not found"
        exit 1
    fi
    echo ""
else
    echo "Environment configuration found (.env)"
fi

_ensure_install_secrets
echo ""

# compose.yml is tracked in git, so it arrives and updates with `git pull` rather than
# being copied once and then frozen forever. Put local customization in
# compose.override.yml, which Compose merges automatically with no extra flags.
if [[ ! -f "compose.yml" ]]; then
    echo "ERROR: compose.yml not found. Run this from the repository root."
    exit 1
fi
if [[ -f "docker-compose.yml" ]]; then
    # Compose prefers compose.yml over docker-compose.yml, so a leftover file from the
    # old copy-the-example flow is now silently ignored along with any edits in it.
    echo "A legacy docker-compose.yml is present and is NO LONGER USED."
    echo "   compose.yml (tracked) takes precedence. If you customized the old file:"
    echo "     mv docker-compose.yml compose.override.yml"
    echo "   and trim it to only the settings you actually changed."
fi
echo "Docker Compose configuration found"

# Ensure data directories exist
echo "Creating data directories..."
mkdir -p data/uploads
mkdir -p data/reports
mkdir -p data/nextflow/work
mkdir -p data/nextflow/assets
mkdir -p reference

# Set proper permissions (important for WSL)
echo "Setting permissions..."
chmod -R 755 data/
chmod -R 755 reference/
# zarohla and mtdna run as their own user (uid 999), not the host user, and write their
# scratch under data/temp (zarohla's /scratch; mtdna's /data/temp/mtdna) and a progress
# log in data/. On a native Linux host the 755 above leaves them unable to write, and
# every job fails at HLA typing or mtDNA with "Permission denied" (found upgrading a
# server to v0.3.2; WSL's /mnt/c mounts hide it). data/temp becomes a shared scratch
# like /tmp: world-writable and sticky. An operator-set ZAROPGX_SCRATCH is theirs to own.
# data/versions too: each publishes its tool's version there at startup, and without it
# the report's Software Platform table has no row for mtDNA-Server 2 or OptiType.
mkdir -p data/temp/mtdna data/versions
chmod 1777 data/temp data/temp/mtdna data/versions
for log in mtdna_progress.log zarohla_progress.log; do
    touch "data/$log" && chmod 666 "data/$log"
done

# Published images are linux/amd64 only. On any other machine, continue only
# when this daemon can actually run that architecture.
require_compose_v2() {
    local minimum_major=2
    local minimum_minor=24
    local version major minor

    if ! version="$(docker compose version --short 2>/dev/null)"; then
        echo "Docker Compose V2 is not installed."
        exit 1
    fi
    version="${version#v}"
    version="${version%%[^0-9.]*}"
    IFS=. read -r major minor _ <<<"$version"
    if [[ ! "$major" =~ ^[0-9]+$ || ! "$minor" =~ ^[0-9]+$ ]] \
        || (( major < minimum_major || (major == minimum_major && minor < minimum_minor) )); then
        echo "Docker Compose ${version} is too old; ZaroPGx requires 2.24.0 or newer."
        exit 1
    fi
}

require_published_image_arch() {
    local server_platform
    if ! server_platform="$(docker version --format '{{.Server.Os}}/{{.Server.Arch}}' 2>/dev/null)"; then
        echo "Could not query the Docker daemon platform."
        echo "Start Docker and make sure this user can access it, then re-run."
        exit 1
    fi
    case "$server_platform" in
        linux/amd64|linux/x86_64) return 0 ;;
        linux/*) ;;
        *)
            echo "ZaroPGx requires Linux containers; this Docker daemon reports ${server_platform}."
            echo "Switch Docker Desktop to Linux containers and re-run."
            exit 1
            ;;
    esac
    echo "Published ZaroPGx images are linux/amd64 only (the Docker daemon is ${server_platform})."
    echo "Checking whether Docker can run them under emulation..."
    local probe_output
    if probe_output="$(docker run --rm --platform linux/amd64 hello-world 2>&1)"; then
        echo "Emulation is available. The stack will run, and it will be much slower than native amd64."
        return 0
    fi
    echo "$probe_output"
    echo "Docker could not run the linux/amd64 test image."
    echo "This can mean emulation is unavailable, or that Docker could not pull the test image."
    echo "Linux: install qemu-user-static (or your distro's binfmt package) and re-run."
    echo "macOS: turn on Rosetta in Docker Desktop (Settings > General) and re-run."
    echo "A local build still needs that emulator when a base image is amd64-only."
    exit 1
}

# Stopping the stack fails a job that is running and an upload still arriving. If the
# app is up, ask it what it is doing (scripts/stack_activity.py, run inside its
# container) and stop here if anything is; --force restarts anyway.
check_stack_idle() {
    docker compose ps --status running --services 2>/dev/null | grep -qx app || return 0
    local activity uploads jobs
    activity="$(docker compose exec -T app python /app/scripts/stack_activity.py 2>/dev/null | tail -1)"
    read -r uploads jobs <<< "$activity"
    if [[ -z "$jobs" ]]; then
        echo "Could not ask ZaroPGx whether a job or upload is running."
        [[ "$FORCE" == true ]] && return 0
        echo "   Make sure none is, then run ./start-docker.sh --force."
        exit 1
    fi
    if [[ "$uploads" == "?" ]]; then
        echo "The running version cannot say whether an upload is arriving; make sure none is."
        uploads=0
    fi
    if [[ "$jobs" != 0 || "$uploads" != 0 ]]; then
        echo "ZaroPGx is busy: ${jobs} job(s) running, ${uploads} upload(s) arriving."
        if [[ "$FORCE" == true ]]; then
            echo "   --force: restarting anyway; they will fail."
            return 0
        fi
        echo "   Restarting now would fail them. Run ./start-docker.sh again when they finish,"
        echo "   or ./start-docker.sh --force to restart anyway."
        exit 1
    fi
}

# ZAROPGX_ALIGN_REFERENCE names a folder mounted over reference/GRCh38/align. Set to a
# folder inside reference/ (0.4.7's default was ./reference/pypgx), the genome
# downloader moves its files to their new place and the mount then shows only the links
# it left, which point nowhere from there.
require_align_reference_outside_the_tree() {
    local set rel
    set="$(sed -n 's/^ZAROPGX_ALIGN_REFERENCE=//p' .env 2>/dev/null | tail -n 1 | tr -d "\"'\r ")"
    case "$set" in
        "$PWD"/reference/*) rel="${set#"$PWD"/reference/}" ;;
        ./reference/*|reference/*) rel="${set#*reference/}" ;;
        *) return 0 ;;
    esac
    [ "${rel%/}" = "GRCh38/align" ] && return 0
    echo "ZAROPGX_ALIGN_REFERENCE=$set is inside reference/, which the genome downloader lays out:"
    echo "   it moves that folder's files to reference/GRCh38/align, the default. Remove the line"
    echo "   from .env and run this again."
    exit 1
}

# compose.yml names HAPI FHIR's image. Before 0.4.8, HAPI_FHIR_TAG in .env held it
# back; nothing reads that now. A newer HAPI updates its database schema on its first
# start, and that cannot be undone, so HAPI does not move without the operator's say.
require_hapi_not_held_back() {
    local held want
    held="$(sed -n 's/^HAPI_FHIR_TAG=//p' .env 2>/dev/null | tail -n 1 | tr -d "\"'\r ")"
    [ -n "$held" ] || return 0
    want="$(sed -n 's#^ *image: hapiproject/hapi:##p' compose.yml | head -n 1)"
    [ "$held" = "$want" ] && return 0
    echo "HAPI FHIR: .env holds it at $held; this release runs $want."
    echo "   HAPI_FHIR_TAG is no longer read, and a newer HAPI updates its database schema on"
    echo "   its first start, which cannot be undone. Back up the database (UPGRADING.md),"
    echo "   then remove the HAPI_FHIR_TAG line from .env and run this again. To stay on"
    echo "   $held, set fhir-server's image in compose.override.yml instead."
    exit 1
}

# Start containers
echo "Starting ZaroPGx Docker Compose containers..."
require_compose_v2
require_published_image_arch
check_stack_idle
require_hapi_not_held_back
require_align_reference_outside_the_tree
if ! docker compose down --remove-orphans; then
    echo "docker compose down failed."
    exit 1
fi
# Published images by default: pull pre-built images from Docker Hub.
# Build-only services (no published image) are skipped here and built on `up`.
# To build everything locally instead, run: docker compose build
if ! docker compose pull; then
    echo "docker compose pull failed."
    echo "   compose.yml names this release's images; every one of them, mtdna included, must be published."
    exit 1
fi
if ! docker compose up -d; then
    echo "docker compose up failed."
    exit 1
fi

# Wait for app ready state by watching logs
echo "⏳ Waiting for ZaroPGx to be ready (up to 5 minutes)..."

timeout=300
start_ts=$(date +%s)
spin="|/-\\"
i=0
ready=0

while (( $(date +%s) - start_ts < timeout )); do
  if docker compose logs --no-color app | grep -q "ZaroPGx is ready and listening for requests!"; then
    echo ""
    echo "ZaroPGx is ready!"
    ready=1
    break
  fi
  printf "\r  Launching... %s" "${spin:i++%${#spin}:1}"
  sleep 2
done
echo ""

if [[ "$ready" != "1" ]]; then
  echo "App did not report ready within timeout. Continuing anyway."
fi

# Check container status
echo "Container Status:"
docker compose ps

# Test the app health endpoint
echo "Testing app health endpoint..."
sleep 5

# Test with curl if available
if command -v curl &> /dev/null; then
    echo "Testing GET /health on http://localhost:8765..."
    curl -f http://localhost:8765/health \
      --connect-timeout 5 --max-time 10 || echo "Health check failed (this is expected if app is still starting)"
else
    echo "curl not available, skipping endpoint test"
fi

echo ""
echo ""
echo "════════════════════════════════════════════════════════════════"
echo "  ZaroPGx setup is complete! Containers are starting..."
echo "════════════════════════════════════════════════════════════════"
echo "Click the link below: -------\ "
echo "Web interface: http://localhost:8765"
echo "Check status:     docker compose ps"
echo "View logs:        docker compose logs -f"
echo "Restart:          docker compose restart"
echo "Stop:             docker compose down"
echo ""
echo "════════════════════════════════════════════════════════════════"
echo "  Troubleshooting"
echo "════════════════════════════════════════════════════════════════"
echo ""
echo "If something's not working, try these steps IN ORDER:"
echo ""
echo "1. Quick restart (fixes most issues):"
echo "    docker compose restart"
echo ""
echo "2. Clean rebuild (if restart didn't work):"
echo "    docker compose down"
echo "    docker compose build --no-cache"
echo "    docker compose up -d"
echo ""
echo "3. Full reset (removes volumes - YOUR DATA WILL BE DELETED):"
echo "    docker compose down -v"
echo "    docker compose build --no-cache"
echo "    docker compose up -d"
echo ""
echo "4. Nuclear option (only if you have NO other Docker projects):"
echo "    WARNING: This affects ALL Docker containers on your system!"
echo "    "
echo "    # Stop everything"
echo "    docker stop \$(docker ps -aq)"
echo "    "
echo "    # Remove stopped containers"
echo "    docker container prune -f"
echo "    "
echo "    # Remove unused networks"
echo "    docker network prune -f"
echo "    "
echo "    # Remove zaropgx's volumes only"
echo "    docker compose down -v"
echo "    "
echo "    # Rebuild and start"
echo "    docker compose build --no-cache"
echo "    docker compose up -d"
echo ""
echo "════════════════════════════════════════════════════════════════"
echo ""