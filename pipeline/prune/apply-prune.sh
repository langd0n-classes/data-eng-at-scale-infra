#!/usr/bin/env bash
# pipeline/prune/apply-prune.sh — install the PipelineRun pruner in namespaces
#
# Usage:
#   bash pipeline/prune/apply-prune.sh                 # infra namespace only
#   bash pipeline/prune/apply-prune.sh --teams         # infra + every TEAMn_NAMESPACE
#   bash pipeline/prune/apply-prune.sh ns-a ns-b       # named namespaces only
#   bash pipeline/prune/apply-prune.sh --dry-run ...   # client-side dry run, no changes
#
# Reads config.env from the repo root for INFRA_NAMESPACE and TEAMn_NAMESPACE.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
MANIFEST="${SCRIPT_DIR}/pipelinerun-prune.yaml"

CLI_CMD=(${KUBECTL:-$(command -v oc || command -v kubectl)})
DRY=()
TEAMS=false
NAMED=()
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY=(--dry-run=client) ;;
    --teams)   TEAMS=true ;;
    -*)        echo "Unknown flag: $arg" >&2; exit 1 ;;
    *)         NAMED+=("$arg") ;;
  esac
done

if [[ ${#NAMED[@]} -gt 0 ]]; then
  NAMESPACES=("${NAMED[@]}")
else
  # shellcheck disable=SC1091
  source "${REPO_ROOT}/config.env"
  NAMESPACES=("${INFRA_NAMESPACE:?INFRA_NAMESPACE not set in config.env}")
  if [[ "$TEAMS" == "true" ]]; then
    for i in $(seq 1 15); do
      ns_var="TEAM${i}_NAMESPACE"
      ns="${!ns_var:-}"
      [[ -n "$ns" ]] && NAMESPACES+=("$ns")
    done
  fi
fi

for ns in "${NAMESPACES[@]}"; do
  echo "pipelinerun-prune -> ${ns}"
  "${CLI_CMD[@]}" apply ${DRY[@]+"${DRY[@]}"} -n "$ns" -f "$MANIFEST"
done
