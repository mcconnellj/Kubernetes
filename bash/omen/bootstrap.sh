#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPOSITORY_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

readonly COLIMA_PROFILE_DEFAULT="rke2"
COLIMA_PROFILE="${COLIMA_PROFILE:-${COLIMA_PROFILE_DEFAULT}}"
readonly RKE2_KUBECONFIG="/etc/rancher/rke2/rke2.yaml"

readonly BLUE='\033[0;34m'
readonly GREEN='\033[0;32m'
readonly RED='\033[0;31m'
readonly RESET='\033[0m'

echo_header() { printf '%b▶%b %s\n' "${BLUE}" "${RESET}" "$1"; }
echo_ok() { printf '%b✓%b %s\n' "${GREEN}" "${RESET}" "$1"; }
echo_error() { printf '%b✗%b %s\n' "${RED}" "${RESET}" "$1" >&2; }

usage() {
  cat <<'USAGE'
Usage: bootstrap.sh

Builds the local RKE2 cluster and bootstraps Argo CD, cert-manager, and GitOps
Promoter on it. Promoter hydrates applications into the *-next branches and
promotes them through the active development, staging, and production branches
defined in kubernetes/promotion.

The cluster build is teardown-first: any previous k3s/RKE2 install is removed
and rebuilt, so the command is safe to re-run and always converges on the
configuration in bash/omen/rke2-config.yaml. On Linux, RKE2 is installed
directly; on macOS it is installed inside the Colima VM named by COLIMA_PROFILE
(default "rke2") because RKE2 is Linux-only.

Environment:
  COLIMA_PROFILE  Colima profile to use on macOS (default: rke2).
  -h, --help      Show this help.
USAGE
}

while (($#)); do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    *) echo_error "Unknown option: $1"; usage >&2; exit 2 ;;
  esac
  shift
done

require_command() {
  command -v "$1" >/dev/null 2>&1 || {
    echo_error "Required command not found: $1"
    exit 1
  }
}

require_command kubectl
require_command helm

require_secret_file() {
  local name="$1"
  local path="${!name:-}"
  [[ -n "${path}" && -r "${path}" ]] || {
    echo_error "Required protected secret file is not readable: ${name}"
    exit 1
  }
}

require_secret_file GITHUB_APP_ID_FILE
require_secret_file GITHUB_APP_INSTALLATION_ID_FILE
require_secret_file GITHUB_APP_PRIVATE_KEY_FILE
GITHUB_APP_ID=$(<"${GITHUB_APP_ID_FILE}")
GITHUB_APP_INSTALLATION_ID=$(<"${GITHUB_APP_INSTALLATION_ID_FILE}")
GITHUB_APP_PRIVATE_KEY=$(<"${GITHUB_APP_PRIVATE_KEY_FILE}")

RKE2_CONFIG="${SCRIPT_DIR}/rke2-config.yaml"
CILIUM_MANIFEST="${REPOSITORY_ROOT}/kubernetes/bootstrap/rke2-cilium.yaml"

provision_rke2_linux() {
  echo_header "Building RKE2 cluster (teardown-first)..."
  sudo env \
    RKE2_CONFIG="${RKE2_CONFIG}" \
    CILIUM_MANIFEST="${CILIUM_MANIFEST}" \
    bash "${SCRIPT_DIR}/rke2-install.sh"
  export KUBECONFIG="${RKE2_KUBECONFIG}"
}

provision_rke2_macos() {
  require_command colima
  echo_header "Ensuring Colima VM '${COLIMA_PROFILE}' is running..."
  if colima status --profile "${COLIMA_PROFILE}" >/dev/null 2>&1; then
    echo_ok "Colima VM '${COLIMA_PROFILE}' already running"
  else
    colima start --profile "${COLIMA_PROFILE}" \
      --runtime docker --kubernetes=false --cpu 6 --memory 8 --disk 100
  fi

  # The host home directory is mounted into the Colima VM at the same path, so
  # the RKE2 build reads the repository's config and Cilium manifest directly.
  echo_header "Building RKE2 cluster inside Colima (teardown-first)..."
  colima ssh --profile "${COLIMA_PROFILE}" -- sudo env \
    "RKE2_CONFIG=${RKE2_CONFIG}" \
    "CILIUM_MANIFEST=${CILIUM_MANIFEST}" \
    bash "${SCRIPT_DIR}/rke2-install.sh"

  echo_header "Retrieving kubeconfig from Colima..."
  mkdir -p "${HOME}/.kube"
  if [[ -f "${HOME}/.kube/config" ]]; then
    cp "${HOME}/.kube/config" "${HOME}/.kube/config.bak.bootstrap"
  fi
  colima ssh --profile "${COLIMA_PROFILE}" -- sudo cat "${RKE2_KUBECONFIG}" >"${HOME}/.kube/config"
  chmod 600 "${HOME}/.kube/config"
  export KUBECONFIG="${HOME}/.kube/config"
}

apply_manifest() {
  local path="$1"
  echo_header "Applying ${path}..."
  kubectl apply --server-side --force-conflicts -f "${REPOSITORY_ROOT}/${path}"
}

wait_for_deployment() {
  local namespace="$1"
  local name="$2"
  kubectl wait --for=condition=available --timeout=300s \
    "deployment/${name}" -n "${namespace}"
}

echo
echo_header "GitOps Bootstrap"
echo

case "$(uname -s)" in
  Linux) provision_rke2_linux ;;
  Darwin) provision_rke2_macos ;;
  *)
    echo_error "Unsupported platform: $(uname -s). RKE2 runs on Linux; use Colima on macOS."
    exit 1
    ;;
esac

echo_ok "RKE2 cluster ready"

# The bootstrap boundary is deliberately explicit: these are the only
# resources installed before Argo CD starts reconciling the repository.
apply_manifest kubernetes/bootstrap/namespace.yaml

echo_header "Installing cert-manager..."
helm repo add jetstack https://charts.jetstack.io >/dev/null
helm repo update jetstack >/dev/null
helm upgrade --install cert-manager jetstack/cert-manager \
  --namespace cert-manager \
  --create-namespace \
  --version 1.15.0 \
  --set crds.enabled=true \
  --set webhook.securePort=10260 \
  --set controller.securityContext.capabilities.add[0]=NET_RAW \
  --set controller.securityContext.capabilities.add[1]=NET_BIND_SERVICE
wait_for_deployment cert-manager cert-manager

echo_header "Installing Argo CD..."
helm repo add argo https://argoproj.github.io/argo-helm >/dev/null
helm repo update argo >/dev/null
helm upgrade --install argocd argo/argo-cd \
  --namespace argocd \
  --create-namespace \
  --version 9.1.0 \
  --set configs.params.server\.insecure=true \
  --set configs.params.hydrator\.enabled=true \
  --set configs.params.commit\.server=argocd-commit-server:8086 \
  --set commitServer.enabled=true
wait_for_deployment argocd argocd-server

# Install the platform controllers and initial ApplicationSet explicitly.
# The ApplicationSet then owns application reconciliation; it is not needed
# to install Argo CD itself.
kubectl apply --server-side --force-conflicts -f \
  https://github.com/argoproj-labs/gitops-promoter/releases/download/v0.40.1/install-with-dashboard-cert-manager.yaml

# Credentials are intentionally supplied through protected files and never
# stored in Git. Secret values are sent over kubectl stdin, not argv.
cat <<EOF | kubectl apply --server-side --force-conflicts -f -
apiVersion: v1
kind: Secret
metadata:
  name: mcconnellj-kubernetes-write
  namespace: argocd
  labels:
    argocd.argoproj.io/secret-type: repository-write
type: Opaque
stringData:
  type: git
  url: https://github.com/mcconnellj/Kubernetes
  githubAppID: ${GITHUB_APP_ID}
  githubAppInstallationID: ${GITHUB_APP_INSTALLATION_ID}
  githubAppPrivateKey: |
$(printf '%s\n' "${GITHUB_APP_PRIVATE_KEY}" | sed 's/^/    /')
EOF
cat <<EOF | kubectl apply --server-side --force-conflicts -f -
apiVersion: v1
kind: Secret
metadata:
  name: mcconnellj-kubernetes
  namespace: argocd
  labels:
    argocd.argoproj.io/secret-type: repository
type: Opaque
stringData:
  type: git
  url: https://github.com/mcconnellj/Kubernetes
  githubAppID: ${GITHUB_APP_ID}
  githubAppInstallationID: ${GITHUB_APP_INSTALLATION_ID}
  githubAppPrivateKey: |
$(printf '%s\n' "${GITHUB_APP_PRIVATE_KEY}" | sed 's/^/    /')
EOF
cat <<EOF | kubectl apply --server-side --force-conflicts -f -
apiVersion: v1
kind: Secret
metadata:
  name: github-app
  namespace: promoter-system
type: Opaque
stringData:
  githubAppID: ${GITHUB_APP_ID}
  githubAppInstallationID: ${GITHUB_APP_INSTALLATION_ID}
  githubAppPrivateKey: |
$(printf '%s\n' "${GITHUB_APP_PRIVATE_KEY}" | sed 's/^/    /')
EOF

for manifest in \
  kubernetes/argocd/app-project.yaml \
  kubernetes/argocd/argocd-commit-status.yaml \
  kubernetes/argocd/application-set.yaml \
  kubernetes/gateway/gateway-class.yaml \
  kubernetes/gateway/gateway-certificate.yaml \
  kubernetes/gateway/gateway.yaml \
  kubernetes/gateway/ingress.yaml \
  kubernetes/repository/git-repository.yaml \
  kubernetes/repository/scm-provider.yaml \
  kubernetes/promotion/dependents-successful-commit-status.yaml \
  kubernetes/promotion/promotion-strategy.yaml; do
  apply_manifest "${manifest}"
done

echo
echo_ok "Bootstrap complete"
echo "  ArgoCD UI: http://argocd.local/"
echo
