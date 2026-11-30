#!/usr/bin/env bash
# pipeline/prune/apply-prune.sh — install the PipelineRun pruner in namespaces
#
# Usage:
#   bash pipeline/prune/apply-prune.sh                  # INFRA_NAMESPACE from config.env
#   bash pipeline/prune/apply-prune.sh ns-a ns-b        # named namespaces only
#   bash pipeline/prune/apply-prune.sh --dry-run ...    # client-side dry run, no changes
#   bash pipeline/prune/apply-prune.sh --replace ns-a   # replace a pipelinerun-prune
#                                                       # CronJob this script did not install
#
# The pruner deletes finished PipelineRuns, and with them their TaskRuns, pods,
# and pod logs. Install it only in namespaces whose run history nobody needs.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
MANIFEST="${SCRIPT_DIR}/pipelinerun-prune.yaml"

read -r -a CLI_CMD <<< "${KUBECTL:-$(command -v oc || command -v kubectl)}"
DRY=()
REPLACE=false
NAMESPACES=()
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY=(--dry-run=client) ;;
    --replace) REPLACE=true ;;
    -*)        echo "Unknown flag: $arg" >&2; exit 1 ;;
    *)         NAMESPACES+=("$arg") ;;
  esac
done

if [[ ${#NAMESPACES[@]} -eq 0 ]]; then
  # shellcheck disable=SC1091
  source "${REPO_ROOT}/config.env"
  NAMESPACES=("${INFRA_NAMESPACE:?INFRA_NAMESPACE not set in config.env}")
fi

# OpenShift's restricted SCC assigns the UID; a fixed runAsUser is rejected there.
if "${CLI_CMD[@]}" api-resources --api-group=security.openshift.io 2>/dev/null \
    | grep -q securitycontextconstraints; then
  RENDERED="$(sed '/runAsUser:/d' "$MANIFEST")"
else
  RENDERED="$(cat "$MANIFEST")"
fi

failed=()
for ns in "${NAMESPACES[@]}"; do
  echo "pipelinerun-prune -> ${ns} (deletes finished PipelineRuns, their TaskRuns, pods, and logs)"
  owner="$("${CLI_CMD[@]}" get cronjob pipelinerun-prune -n "$ns" \
    -o jsonpath='{.metadata.labels.component}' 2>/dev/null || true)"
  if "${CLI_CMD[@]}" get cronjob pipelinerun-prune -n "$ns" >/dev/null 2>&1 \
      && [[ "$owner" != "prune" && "$REPLACE" != "true" ]]; then
    echo "  skipped: ${ns} already has a pipelinerun-prune CronJob from another source; use --replace" >&2
    failed+=("$ns")
    continue
  fi
  if ! "${CLI_CMD[@]}" apply ${DRY[@]+"${DRY[@]}"} -n "$ns" -f - <<< "$RENDERED"; then
    failed+=("$ns")
  fi
done

if [[ ${#failed[@]} -gt 0 ]]; then
  echo "Not installed in: ${failed[*]}" >&2
  exit 1
fi
