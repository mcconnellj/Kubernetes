#!/usr/bin/env bash
#
# Cloud VM Kubernetes bootstrap.
#
# Runs as root on the freshly provisioned Linux VM (bash/cloud/at-boot.sh has
# downloaded this file to /root/at-login.sh). It builds the RKE2 cluster and
# applies the bootstrap CRDs and Argo CD resources. It deliberately does not
# clone the repository or leave a working copy behind.
#
# Replaces the previous Kind-based cloud bootstrap.
set -euo pipefail

source .env

BASE_URL="https://raw.githubusercontent.com/mcconnellj/Kubernetes/main"

phases=(
  "https://github.com/cert-manager/cert-manager/releases/download/v1.15.0/cert-manager.crds.yaml https://github.com/kubernetes-sigs/gateway-api/releases/download/v1.2.1/experimental-install.yaml"
  "${BASE_URL}/kubernetes/bootstrap/namespace.yaml https://raw.githubusercontent.com/argoproj/argo-cd/stable/manifests/install.yaml ${BASE_URL}/kubernetes/argocd/app-project.yaml ${BASE_URL}/kubernetes/argocd/argocd-commit-status.yaml"
  "${BASE_URL}/kubernetes/argocd/application-set.yaml"
)

# Build the RKE2 cluster (Linux-only, teardown-first). The installer also
# installs the Cilium CNI and the Rancher local-path default StorageClass, which
# the previous Kind cluster provided for free.
workdir="$(mktemp -d)"
trap 'rm -rf "${workdir}"' EXIT

curl -fsSL "${BASE_URL}/bash/omen/rke2-install.sh" -o "${workdir}/rke2-install.sh"
curl -fsSL "${BASE_URL}/bash/omen/rke2-config.yaml" -o "${workdir}/rke2-config.yaml"
curl -fsSL "${BASE_URL}/kubernetes/bootstrap/rke2-cilium.yaml" -o "${workdir}/rke2-cilium.yaml"
chmod 0755 "${workdir}/rke2-install.sh"

RKE2_CONFIG="${workdir}/rke2-config.yaml" \
  CILIUM_MANIFEST="${workdir}/rke2-cilium.yaml" \
  bash "${workdir}/rke2-install.sh"

export KUBECONFIG=/etc/rancher/rke2/rke2.yaml

kubectl apply --server-side --force-conflicts -f - <<EOF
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
  githubAppID: ${GITHUB_APP_ID_FILE}
  githubAppInstallationID: ${GITHUB_APP_INSTALLATION_ID_FILE}
  githubAppPrivateKey: |
$(printf '%s\n' "${GITHUB_APP_PRIVATE_KEY_FILE}" | sed 's/^/    /')
EOF

for phase in "${phases[@]}"; do
  for url in ${phase}; do
    curl -fsSL "${url}" | kubectl apply --server-side --force-conflicts -f -
  done
done
