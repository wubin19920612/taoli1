#!/usr/bin/env bash
set -Eeuo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

branch="${DEPLOY_BRANCH:?Set DEPLOY_BRANCH to the reviewed deployment branch}"
commit="${DEPLOY_COMMIT:?Set DEPLOY_COMMIT to the full reviewed 40-character commit SHA}"
if [[ ! "$commit" =~ ^[0-9a-f]{40}$ ]]; then
  echo "DEPLOY_COMMIT must be a full lowercase 40-character SHA." >&2
  exit 1
fi

if [[ -n "$(git status --porcelain --untracked-files=no)" ]]; then
  echo "Tracked server files have local changes; inspect them before deploying." >&2
  exit 1
fi

remote_commit="$(git ls-remote --heads origin "$branch" | awk '{print $1}')"
if [[ "$remote_commit" != "$commit" ]]; then
  echo "origin/$branch is $remote_commit, expected $commit; refusing to deploy." >&2
  exit 1
fi

if ! command -v docker >/dev/null 2>&1; then
  echo "Docker is not installed or not in PATH." >&2
  exit 1
fi

if ! sudo -n docker compose version >/dev/null 2>&1; then
  echo "Docker Compose plugin is not available. Install docker-compose-plugin first." >&2
  exit 1
fi
if ! sudo -n docker info >/dev/null 2>&1; then
  echo "Passwordless sudo Docker access is required for this update script." >&2
  exit 1
fi

if [[ ! -f .env ]]; then
  echo "Missing production .env; refusing to create or replace it." >&2
  exit 1
fi

if ! sudo -n docker compose ps --services --status running | grep -qx "backend"; then
  echo "Backend is not running; refusing an update without a database backup." >&2
  exit 1
fi
if ! radar_bytes="$(sudo -n docker compose exec -T backend stat -c '%s' /data/radar.db)" \
    || [[ ! "$radar_bytes" =~ ^[0-9]+$ ]]; then
  echo "Could not determine the backend database size; refusing to deploy." >&2
  exit 1
fi

mkdir -p backups
radar_mb=$(( (radar_bytes + 1048575) / 1048576 ))
required_mb=$(( radar_mb * 2 + 512 ))
if (( required_mb < 2048 )); then
  required_mb=2048
fi
available_kib="$(df -Pk "$ROOT_DIR/backups" | awk 'NR == 2 {print $4}')"
if [[ ! "$available_kib" =~ ^[0-9]+$ ]]; then
  echo "Could not determine free space on the backup filesystem; refusing to deploy." >&2
  exit 1
fi
available_mb=$(( available_kib / 1024 ))
if (( available_mb < required_mb )); then
  echo "Only $available_mb MiB free for a $radar_mb MiB radar database; need $required_mb MiB before deploying." >&2
  exit 1
fi

backup_sqlite() (
  local database_path="$1"
  local backup_file="$2"
  local work_dir temporary_path raw_backup container_sha host_sha
  work_dir="$(mktemp -d "${backup_file%/*}/.sqlite-backup.XXXXXXXX")"
  temporary_path="/tmp/${work_dir##*/}.db"
  raw_backup="$work_dir/${backup_file##*/}"

  remove_container_backup() {
    sudo -n docker compose exec -T backend rm -f -- \
      "$temporary_path" "${temporary_path}-journal" "${temporary_path}-wal" "${temporary_path}-shm" </dev/null
  }
  cleanup_backup() {
    if [[ -n "$temporary_path" ]] && ! remove_container_backup; then
      echo "Warning: could not remove temporary container backup $temporary_path." >&2
    fi
    rm -f -- "$raw_backup" "${raw_backup}.zst.tmp"
    rmdir -- "$work_dir" 2>/dev/null || true
  }
  trap cleanup_backup EXIT
  trap 'exit 129' HUP
  trap 'exit 130' INT
  trap 'exit 143' TERM

  echo "Creating SQLite backup for $database_path"
  container_sha="$(sudo -n docker compose exec -T backend python - "$database_path" "$temporary_path" <<'PY'
import hashlib
import pathlib
import sqlite3
import sys
from contextlib import closing

src = pathlib.Path(sys.argv[1])
dst = pathlib.Path(sys.argv[2])
with closing(sqlite3.connect(f"file:{src}?mode=ro", uri=True)) as source:
    with closing(sqlite3.connect(dst)) as target:
        source.backup(target)
digest = hashlib.sha256()
with dst.open("rb") as backup:
    for chunk in iter(lambda: backup.read(1024 * 1024), b""):
        digest.update(chunk)
print(digest.hexdigest())
PY
)"
  sudo -n docker compose cp "backend:$temporary_path" "$raw_backup"
  remove_container_backup
  temporary_path=

  host_sha="$(sha256sum "$raw_backup" | awk '{print $1}')"
  if [[ ! "$container_sha" =~ ^[0-9a-f]{64}$ || "$host_sha" != "$container_sha" ]]; then
    echo "Backup SHA-256 mismatch; refusing to deploy." >&2
    exit 1
  fi
  # 使用运行中 backend 镜像的 SQLite 做只读 quick_check，避免宿主机旧版 SQLite 对 julianday() 表达式索引误报
  local verify_image raw_name
  raw_name="${backup_file##*/}"
  verify_image="$(sudo -n docker inspect --format '{{.Config.Image}}' "$(sudo -n docker compose ps -aq backend | head -n 1)" 2>/dev/null || true)"
  if [[ -n "$verify_image" ]]; then
    sudo -n docker run --rm -i --entrypoint python -v "$(cd "$work_dir" && pwd):/verify:ro" "$verify_image" - "/verify/$raw_name" <<'PY'
import pathlib
import sqlite3
import sys
from contextlib import closing

backup = pathlib.Path(sys.argv[1]).resolve().as_uri()
with closing(sqlite3.connect(f"{backup}?mode=ro&immutable=1", uri=True)) as connection:
    check = connection.execute("PRAGMA quick_check").fetchall()
if check != [("ok",)]:
    raise SystemExit(f"Backup quick_check failed: {check!r}")
PY
  else
    python3 - "$raw_backup" <<'PY'
import pathlib
import sqlite3
import sys
from contextlib import closing

backup = pathlib.Path(sys.argv[1]).resolve().as_uri()
with closing(sqlite3.connect(f"{backup}?mode=ro&immutable=1", uri=True)) as connection:
    check = connection.execute("PRAGMA quick_check").fetchall()
if check != [("ok",)]:
    raise SystemExit(f"Backup quick_check failed: {check!r}")
PY
  fi

  if command -v zstd >/dev/null 2>&1; then
    zstd -T1 -3 -q "$raw_backup" -o "${raw_backup}.zst.tmp"
    zstd -t -q "${raw_backup}.zst.tmp"
    mv -fT -- "${raw_backup}.zst.tmp" "${backup_file}.zst"
    rm -f -- "$raw_backup"
    backup_file+=".zst"
  else
    mv -fT -- "$raw_backup" "$backup_file"
  fi
  echo "Backup saved at $backup_file quick_check=ok sha256=$host_sha"
)

backup_timestamp="$(date -u +%Y%m%dT%H%M%SZ)"
backup_sqlite "/data/radar.db" "backups/radar-before-${commit:0:12}-${backup_timestamp}.db"
if sudo -n docker compose exec -T backend test -f /data/radar-squeeze-route.db </dev/null; then
  backup_sqlite "/data/radar-squeeze-route.db" \
    "backups/squeeze-route-before-${commit:0:12}-${backup_timestamp}.db"
fi

running_service_image() {
  local container_id
  container_id="$("${compose[@]}" ps -aq "$1" | head -n 1)" || return 1
  if [[ -n "$container_id" ]]; then
    sudo -n docker inspect --format '{{.Config.Image}}' "$container_id"
  fi
}

prune_old_images() {
  local current_image="$1"
  local previous_image="$2"
  local repository="${current_image%:*}"
  local images image keep_previous="$previous_image"
  if ! images="$(sudo -n docker image ls --filter "reference=$repository:sha-*" --format '{{.Repository}}:{{.Tag}}')"; then
    echo "Warning: could not list old images for $repository." >&2
    return 0
  fi
  # 若部署前无旧容器或重复部署同 SHA，自动兜底保留最新 1 个不同 sha-* 标签作回滚镜像。
  if [[ -z "$keep_previous" || "$keep_previous" == "$current_image" ]]; then
    while IFS= read -r image; do
      if [[ "$image" == "$repository":sha-* && "$image" != "$current_image" ]]; then
        keep_previous="$image"
        break
      fi
    done <<< "$images"
  fi
  while IFS= read -r image; do
    if [[ "$image" == "$repository":sha-* && "$image" != "$current_image" && "$image" != "$keep_previous" ]]; then
      if ! sudo -n docker rmi "$image"; then
        echo "Warning: could not remove old image $image." >&2
      fi
    fi
  done <<< "$images"
}

echo "Fast-forwarding to reviewed commit $commit from origin/$branch"
git pull --ff-only origin "$branch"
if [[ "$(git rev-parse HEAD)" != "$commit" ]]; then
  echo "Repository HEAD differs from DEPLOY_COMMIT; refusing to restart services." >&2
  exit 1
fi

backend_image="ghcr.io/wubin19920612/taoli1-backend:sha-$commit"
frontend_image="ghcr.io/wubin19920612/taoli1-frontend:sha-$commit"
compose=(sudo -n env "BACKEND_IMAGE=$backend_image" "FRONTEND_IMAGE=$frontend_image" docker compose -f docker-compose.yml -f docker-compose.prod.yml)
"${compose[@]}" config -q
echo "Pulling prebuilt images; no build runs on this server"
"${compose[@]}" pull backend frontend
prev_backend_image="$(running_service_image backend)"
prev_frontend_image="$(running_service_image frontend)"
"${compose[@]}" up -d --no-build --wait --wait-timeout 120 --remove-orphans

echo "Waiting for backend business readiness (/api/health/ready)"
for attempt in $(seq 1 18); do
  if "${compose[@]}" exec -T backend timeout 5 bash -c \
    'exec 3<>/dev/tcp/127.0.0.1/8000 && printf "GET /api/health/ready HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n" >&3 && head -n 1 <&3 | grep -q " 200 "' \
    </dev/null >/dev/null 2>&1; then
    echo "Backend readiness check passed"
    break
  fi
  if (( attempt == 18 )); then
    echo "Backend did not report /api/health/ready after $attempt attempts." >&2
    exit 1
  fi
  sleep 5
done

python3 deploy/backup_retention.py --backup-dir "$ROOT_DIR/backups" --apply
python3 deploy/backup_retention.py --backup-dir "$ROOT_DIR/backups" --prefix squeeze-route --apply

prune_old_images "$backend_image" "$prev_backend_image"
prune_old_images "$frontend_image" "$prev_frontend_image"

echo "Current containers"
"${compose[@]}" ps
sudo -n docker stats --no-stream
free -m
