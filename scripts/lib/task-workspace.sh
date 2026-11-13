# Shared local build lease adapter. Versioned in codex-telegram-assistant.
# Source this file, then call enter before build work; helper re-enters the script.
task_workspace_enter() {
  local root="$1" platform="$2" configuration="$3" script="$4"
  shift 4
  local helper="${TASK_WORKSPACE_HELPER:-${CODEX_HOME:-$HOME/.codex}/tools/task-workspace.py}"
  if [[ "${TASK_WORKSPACE_LEASED:-}" == "$root:$platform:$configuration" ]]; then
    [[ -n "${TASK_BUILD_CACHE:-}" ]] || { echo 'Missing leased build path' >&2; return 2; }
    return 0
  fi
  if [[ -f "$helper" ]]; then
    exec python3 -B "$helper" run --checkout "$root" --platform "$platform" \
      --configuration "$configuration" -- bash "$script" "$@"
  fi
  # Clean Linux CI checkouts retain their existing paths without a Mac-local tool.
  if [[ "$(uname -s)" != Darwin && -z "${TASK_WORKSPACE_HELPER:-}" ]]; then
    printf 'task-workspace: local helper unavailable; using CI build paths\n' >&2
    return 0
  fi
  printf 'Build lease helper missing: %s\n' "$helper" >&2
  return 2
}

task_workspace_report() {
  local root="$1"
  local helper="${TASK_WORKSPACE_HELPER:-${CODEX_HOME:-$HOME/.codex}/tools/task-workspace.py}"
  [[ -f "$helper" ]] || return 0
  python3 -B "$helper" status --checkout "$root" --summary >&2 || \
    printf 'task-workspace: capacity report unavailable; inspect before heavy builds\n' >&2
}

task_workspace_copy_fixture() {
  local source="$1" destination="$2"
  if [[ -n "${TASK_BUILD_CACHE:-}" ]]; then
    [[ "${destination%/*}" == "$TASK_BUILD_CACHE" && ! -L "$destination" ]] || \
      { echo 'Fixture destination must be directly inside its leased cache' >&2; return 2; }
    [[ "$source" != "$destination" ]] || return 2
    # Refresh the generated copy, including files removed from the source app.
    mkdir -p "$destination"
    if [[ "$(uname -s)" == Darwin ]]; then
      rsync -aE --checksum --delete "$source/" "$destination/"
    else
      rsync -a --checksum --delete "$source/" "$destination/"
    fi
  else
    ditto "$source" "$destination"
  fi
}
