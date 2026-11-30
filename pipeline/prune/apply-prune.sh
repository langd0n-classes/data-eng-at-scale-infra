#!/usr/bin/env bash
# pipeline/prune/apply-prune.sh — install the PipelineRun pruner in namespaces
#
# Usage:
#   bash pipeline/prune/apply-prune.sh                  # INFRA_NAMESPACE
#   bash pipeline/prune/apply-prune.sh ns-a ns-b        # each must be INFRA_NAMESPACE
#                                                       # or in PRUNE_ALLOWED_NAMESPACES
#   bash pipeline/prune/apply-prune.sh --dry-run ...    # client-side dry run, no changes
#   bash pipeline/prune/apply-prune.sh --replace ns-a   # replace a pipelinerun-prune
#                                                       # CronJob this script did not install
#
# Reads INFRA_NAMESPACE and PRUNE_ALLOWED_NAMESPACES from config.env.
# Set PRUNE_PLATFORM=openshift|kubernetes to skip OpenShift detection.
#
# The pruner deletes finished PipelineRuns, and with them their TaskRuns, pods,
# and pod logs. Install it only in staff namespaces.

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

# shellcheck disable=SC1091
source "${REPO_ROOT}/config.env"
: "${INFRA_NAMESPACE:?INFRA_NAMESPACE not set in config.env}"
read -r -a ALLOWED <<< "${INFRA_NAMESPACE} ${PRUNE_ALLOWED_NAMESPACES:-}"
[[ ${#NAMESPACES[@]} -eq 0 ]] && NAMESPACES=("$INFRA_NAMESPACE")

# Check every target before changing anything.
for ns in "${NAMESPACES[@]}"; do
  ok=false
  for a in "${ALLOWED[@]}"; do [[ "$ns" == "$a" ]] && ok=true; done
  if [[ "$ok" != "true" ]]; then
    echo "Refusing ${ns}: not INFRA_NAMESPACE and not in PRUNE_ALLOWED_NAMESPACES." >&2
    exit 1
  fi
done

# OpenShift's restricted SCC assigns the UID; a fixed runAsUser is rejected there.
platform="${PRUNE_PLATFORM:-}"
if [[ -z "$platform" ]]; then
  if ! resources="$("${CLI_CMD[@]}" api-resources --api-group=security.openshift.io 2>&1)"; then
    echo "Cannot query the API to detect OpenShift: ${resources}" >&2
    echo "Set PRUNE_PLATFORM=openshift or PRUNE_PLATFORM=kubernetes." >&2
    exit 1
  fi
  if grep -q securitycontextconstraints <<< "$resources"; then
    platform=openshift
  else
    platform=kubernetes
  fi
fi
case "$platform" in
  openshift)  RENDERED="$(sed '/runAsUser:/d' "$MANIFEST")" ;;
  kubernetes) RENDERED="$(cat "$MANIFEST")" ;;
  *) echo "PRUNE_PLATFORM must be openshift or kubernetes" >&2; exit 1 ;;
esac

# Split the manifest: the CronJob is the document with "kind: CronJob".
SUPPORT="$(awk 'BEGIN{RS="\n---\n"; ORS="\n---\n"} !/\nkind: CronJob\n/' <<< "$RENDERED")"
CRONJOB="$(awk 'BEGIN{RS="\n---\n"} /\nkind: CronJob\n/' <<< "$RENDERED")"
[[ -n "$CRONJOB" ]] || { echo "No CronJob found in ${MANIFEST}" >&2; exit 1; }

failed=()
for ns in "${NAMESPACES[@]}"; do
  echo "pipelinerun-prune -> ${ns} (deletes finished PipelineRuns, their TaskRuns, pods, and logs)"
  # Stop on any lookup error, so a permissions or network error cannot hide an
  # existing CronJob from another source. Empty output means it does not exist.
  if ! owner="$("${CLI_CMD[@]}" get cronjob pipelinerun-prune -n "$ns" --ignore-not-found \
      -o 'jsonpath={.metadata.name}/{.metadata.labels.component}')"; then
    echo "  skipped: cannot check for an existing CronJob in ${ns}" >&2
    failed+=("$ns")
    continue
  fi
  if [[ -n "$owner" && "$owner" != "pipelinerun-prune/prune" && "$REPLACE" != "true" ]]; then
    echo "  skipped: ${ns} already has a pipelinerun-prune CronJob from another source; use --replace" >&2
    failed+=("$ns")
    continue
  fi
  # Apply the supporting objects (safe to repeat after a partial install).
  # Create the CronJob when it is absent, so a concurrent install fails
  # instead of being overwritten; apply it when it is ours or with --replace.
  verb=apply
  [[ -z "$owner" ]] && verb=create
  if ! "${CLI_CMD[@]}" apply ${DRY[@]+"${DRY[@]}"} -n "$ns" -f - <<< "$SUPPORT" \
      || ! "${CLI_CMD[@]}" "$verb" ${DRY[@]+"${DRY[@]}"} -n "$ns" -f - <<< "$CRONJOB"; then
    failed+=("$ns")
  fi
done

if [[ ${#failed[@]} -gt 0 ]]; then
  echo "Not installed in: ${failed[*]}" >&2
  exit 1
fi
