#!/usr/bin/env bash
# Thin fail-fast deployment wrapper for Chapter & Verse.
# Compatible with Bash 3.2+ (macOS and Ubuntu 24.04 ARM64).
# Never sources env files and never prints secret values.
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

die() {
  printf 'deploy: error: %s\n' "$*" >&2
  exit 1
}

usage() {
  cat <<'EOF'
Usage: deploy/deploy.sh <command> [options]

Commands:
  check-env [--env-dir DIR] [--tunnel]
      Validate external engine.env (and cloudflared.env with --tunnel).
  engine [--env-dir DIR] [--ram-dir DIR] [--tunnel] [--dry-run]
      Validate env and directories, then run docker compose up -d --build.
  oracle [--dry-run] [setup.sh args...]
      Validate REPO_URL and privileges, then run deploy/oracle/setup.sh.
  web [--dry-run]
      Build web/dist with VITE_TURNSTILE_SITE_KEY, copy _headers, check/test/deploy Worker.
EOF
}

# Read the last assignment for $2 in env file $1 without sourcing or printing it.
env_get() {
  local file="$1" target="$2"
  local line k v first last found=""
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%$'\r'}"
    line="${line#"${line%%[![:space:]]*}"}"
    [[ -z "$line" || "$line" == \#* ]] && continue
    case "$line" in
      export\ *|export$'\t'*)
        line="${line#export}"
        line="${line#"${line%%[![:space:]]*}"}"
        ;;
    esac
    [[ "$line" == *=* ]] || continue
    k="${line%%=*}"
    v="${line#*=}"
    k="${k%"${k##*[![:space:]]}"}"
    [[ "$k" == "$target" ]] || continue
    v="${v#"${v%%[![:space:]]*}"}"
    v="${v%"${v##*[![:space:]]}"}"
    if [[ ${#v} -ge 2 ]]; then
      first="${v:0:1}"
      last="${v:$((${#v} - 1)):1}"
      if [[ "$first" == "$last" && ( "$first" == '"' || "$first" == "'" ) ]]; then
        v="${v:1:$((${#v} - 2))}"
      fi
    fi
    found="$v"
  done < "$file"
  printf '%s' "$found"
}

check_env_files() {
  local env_dir="$1" use_tunnel="$2"
  local engine_env="$env_dir/engine.env"
  local cf_env="$env_dir/cloudflared.env"
  local errors=0

  if [[ ! -f "$engine_env" || ! -r "$engine_env" ]]; then
    printf 'deploy: error: missing or unreadable %s\n' "$engine_env" >&2
    return 1
  fi

  local hf_dataset hf_revision allow_branch db_url modal_url daily_cap cap_salt req_access req_lower
  hf_dataset="$(env_get "$engine_env" HF_DATASET)"
  hf_revision="$(env_get "$engine_env" HF_REVISION)"
  allow_branch="$(env_get "$engine_env" ARTEFACTS_ALLOW_BRANCH)"
  db_url="$(env_get "$engine_env" DATABASE_URL)"
  modal_url="$(env_get "$engine_env" MODAL_URL)"
  daily_cap="$(env_get "$engine_env" DAILY_ASK_CAP)"
  cap_salt="$(env_get "$engine_env" CAP_SALT)"
  req_access="$(env_get "$engine_env" REQUIRE_ACCESS_HEADERS)"

  if [[ -z "$hf_dataset" ]]; then
    printf 'deploy: error: HF_DATASET is empty in %s\n' "$engine_env" >&2
    errors=$((errors + 1))
  elif [[ "$hf_dataset" == OWNER/* ]]; then
    printf 'deploy: error: HF_DATASET still holds template value in %s\n' "$engine_env" >&2
    errors=$((errors + 1))
  elif ! [[ "$hf_dataset" =~ ^[^/[:space:]]+/[^/[:space:]]+$ ]]; then
    printf 'deploy: error: HF_DATASET must be owner/name in %s\n' "$engine_env" >&2
    errors=$((errors + 1))
  fi

  if [[ -z "$hf_revision" ]]; then
    printf 'deploy: error: HF_REVISION is empty in %s\n' "$engine_env" >&2
    errors=$((errors + 1))
  elif [[ "$hf_revision" =~ ^0{40}$ ]]; then
    printf 'deploy: error: HF_REVISION still holds template zeros in %s\n' "$engine_env" >&2
    errors=$((errors + 1))
  elif [[ "$allow_branch" != "1" ]] && ! [[ "$hf_revision" =~ ^[0-9a-fA-F]{40}$ ]]; then
    printf 'deploy: error: HF_REVISION must be a 40-hex commit (or set ARTEFACTS_ALLOW_BRANCH=1) in %s\n' "$engine_env" >&2
    errors=$((errors + 1))
  fi

  if [[ -n "$db_url" ]]; then
    if [[ "$db_url" == *"USER:PASSWORD@HOST"* || "$db_url" == postgres://USER:* ]]; then
      printf 'deploy: error: DATABASE_URL still holds template placeholder in %s\n' "$engine_env" >&2
      errors=$((errors + 1))
    fi
  fi

  if [[ -n "$modal_url" && "$modal_url" == https://WORKSPACE--* ]]; then
    printf 'deploy: error: MODAL_URL still holds template placeholder in %s\n' "$engine_env" >&2
    errors=$((errors + 1))
  fi

  if [[ -z "$daily_cap" ]]; then
    daily_cap="40"
  fi
  if ! [[ "$daily_cap" =~ ^[0-9]+$ ]]; then
    printf 'deploy: error: DAILY_ASK_CAP must be a non-negative integer in %s\n' "$engine_env" >&2
    errors=$((errors + 1))
  elif [[ "$daily_cap" -gt 0 && ${#cap_salt} -lt 32 ]]; then
    printf 'deploy: error: CAP_SALT must be at least 32 characters when DAILY_ASK_CAP > 0 in %s\n' "$engine_env" >&2
    errors=$((errors + 1))
  fi

  if [[ -n "$req_access" ]]; then
    req_lower="$(printf '%s' "$req_access" | tr '[:upper:]' '[:lower:]')"
    case "$req_lower" in
      0|1|true|false|yes|no|on|off) ;;
      *)
        printf 'deploy: error: REQUIRE_ACCESS_HEADERS must be boolean (0/1) in %s\n' "$engine_env" >&2
        errors=$((errors + 1))
        ;;
    esac
  fi

  if [[ "$use_tunnel" -eq 1 ]]; then
    if [[ ! -f "$cf_env" || ! -r "$cf_env" ]]; then
      printf 'deploy: error: missing or unreadable %s (required with --tunnel)\n' "$cf_env" >&2
      errors=$((errors + 1))
    else
      local tunnel_token
      tunnel_token="$(env_get "$cf_env" TUNNEL_TOKEN)"
      if [[ -z "$tunnel_token" ]]; then
        printf 'deploy: error: TUNNEL_TOKEN is empty in %s\n' "$cf_env" >&2
        errors=$((errors + 1))
      fi
    fi
  fi

  [[ "$errors" -eq 0 ]]
}

cmd_check_env() {
  local env_dir="${CV_ENV_DIR:-/etc/chapter-and-verse}"
  local use_tunnel=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --env-dir)
        [[ $# -ge 2 ]] || die "--env-dir requires a path"
        env_dir="$2"
        shift 2
        ;;
      --tunnel)
        use_tunnel=1
        shift
        ;;
      -h|--help)
        usage
        return 0
        ;;
      *)
        die "unknown check-env option: $1"
        ;;
    esac
  done
  check_env_files "$env_dir" "$use_tunnel"
  printf 'env ok: %s\n' "$env_dir"
}

cmd_engine() {
  local env_dir="${CV_ENV_DIR:-/etc/chapter-and-verse}"
  local ram_dir="${CV_RAM_DIR:-/var/lib/chapter-and-verse-ram}"
  local use_tunnel=0
  local dry_run=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --env-dir)
        [[ $# -ge 2 ]] || die "--env-dir requires a path"
        env_dir="$2"
        shift 2
        ;;
      --ram-dir)
        [[ $# -ge 2 ]] || die "--ram-dir requires a path"
        ram_dir="$2"
        shift 2
        ;;
      --tunnel)
        use_tunnel=1
        shift
        ;;
      --dry-run)
        dry_run=1
        shift
        ;;
      -h|--help)
        usage
        return 0
        ;;
      *)
        die "unknown engine option: $1"
        ;;
    esac
  done

  check_env_files "$env_dir" "$use_tunnel" || exit 1
  [[ -d "$ram_dir" ]] || die "RAM_DIR directory not found: $ram_dir (run deploy/oracle/setup.sh or set CV_RAM_DIR / --ram-dir)"

  local compose_file="$REPO_ROOT/deploy/compose.yml"
  [[ -f "$compose_file" ]] || die "compose file not found: $compose_file"

  local compose_args=(-f "$compose_file")
  if [[ "$use_tunnel" -eq 1 ]]; then
    compose_args+=(--profile tunnel)
  fi

  if [[ "$dry_run" -eq 1 ]]; then
    printf 'CV_ENV_DIR=%q CV_RAM_DIR=%q docker compose' "$env_dir" "$ram_dir"
    printf ' %q' "${compose_args[@]}" up -d --build --remove-orphans
    printf '\n'
    printf 'CV_ENV_DIR=%q CV_RAM_DIR=%q docker compose' "$env_dir" "$ram_dir"
    printf ' %q' "${compose_args[@]}" ps
    printf '\n'
    return 0
  fi

  command -v docker >/dev/null 2>&1 || die "docker not found on PATH"
  docker compose version >/dev/null 2>&1 || die "docker compose plugin is unavailable"

  CV_ENV_DIR="$env_dir" CV_RAM_DIR="$ram_dir" \
    docker compose "${compose_args[@]}" up -d --build --remove-orphans
  CV_ENV_DIR="$env_dir" CV_RAM_DIR="$ram_dir" \
    docker compose "${compose_args[@]}" ps
}

cmd_oracle() {
  local dry_run=0
  local pass_args=()
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --dry-run)
        dry_run=1
        shift
        ;;
      -h|--help)
        usage
        return 0
        ;;
      *)
        pass_args+=("$1")
        shift
        ;;
    esac
  done

  local repo_url="${REPO_URL:-}"
  local repo_ref="${REPO_REF:-main}"
  [[ -n "$repo_url" ]] || die "REPO_URL must be set (e.g. REPO_URL=https://github.com/org/chapter-and-verse.git)"
  [[ "$repo_url" != *"/OWNER/"* ]] || die "REPO_URL still holds /OWNER/ placeholder"

  if [[ "$dry_run" -eq 1 ]]; then
    printf 'REPO_URL=%q REPO_REF=%q bash %q' "$repo_url" "$repo_ref" "$REPO_ROOT/deploy/oracle/setup.sh"
    if [[ ${#pass_args[@]} -gt 0 ]]; then
      printf ' %q' "${pass_args[@]}"
    fi
    printf '\n'
    return 0
  fi

  [[ "$EUID" -eq 0 ]] || die "oracle setup requires root (run with sudo)"
  REPO_URL="$repo_url" REPO_REF="$repo_ref" \
    bash "$REPO_ROOT/deploy/oracle/setup.sh" "${pass_args[@]}"
}

cmd_web() {
  local dry_run=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --dry-run)
        dry_run=1
        shift
        ;;
      -h|--help)
        usage
        return 0
        ;;
      *)
        die "unknown web option: $1"
        ;;
    esac
  done

  [[ -n "${VITE_TURNSTILE_SITE_KEY:-}" ]] || die "VITE_TURNSTILE_SITE_KEY must be set before building web/dist"
  command -v npm >/dev/null 2>&1 || die "npm not found on PATH"
  [[ -d "$REPO_ROOT/web/node_modules" ]] || die "web/node_modules missing; run: npm --prefix web ci"
  [[ -d "$REPO_ROOT/deploy/worker/node_modules" ]] || die "deploy/worker/node_modules missing; run: npm --prefix deploy/worker ci"
  [[ -f "$REPO_ROOT/deploy/pages/_headers" ]] || die "headers file missing: deploy/pages/_headers"

  npm --prefix "$REPO_ROOT/web" run build
  cp "$REPO_ROOT/deploy/pages/_headers" "$REPO_ROOT/web/dist/_headers"
  npm --prefix "$REPO_ROOT/deploy/worker" run check
  npm --prefix "$REPO_ROOT/deploy/worker" run test
  if [[ "$dry_run" -eq 1 ]]; then
    npm --prefix "$REPO_ROOT/deploy/worker" run dry-run
  else
    npm --prefix "$REPO_ROOT/deploy/worker" run deploy
  fi
}

main() {
  [[ $# -ge 1 ]] || { usage >&2; exit 2; }
  local cmd="$1"
  shift
  case "$cmd" in
    check-env) cmd_check_env "$@" ;;
    engine) cmd_engine "$@" ;;
    oracle) cmd_oracle "$@" ;;
    web|worker) cmd_web "$@" ;;
    -h|--help) usage ;;
    *) die "unknown command: $cmd" ;;
  esac
}

main "$@"
