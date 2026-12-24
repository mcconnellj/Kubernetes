#!/usr/bin/env bash
#
# RKE2 single-node cluster build for the on-prem GitOps stack.
#
# Linux-only (RKE2 needs systemd and a Linux kernel). Teardown-first and
# idempotent: every run removes any previous k3s/RKE2 install and CNI leftovers
# so the result is the same each time. Run as root.
#
# On macOS there is no Linux kernel, so this is driven inside the Colima VM by
# bash/omen/bootstrap.sh; bash/cloud/at-login.sh runs it natively on the Linux
# VM. Both set RKE2_CONFIG and CILIUM_MANIFEST to point at the repo's build
# assets when they are not sitting next to this script.
#
# Replaces the previous Kind-based local cluster. Ported from the RKE2 work in
# the Mono-Repo (projects/kubernetes-old/scripts/init-server.sh,
# projects/k3s-local/configs/rke2/config.yaml, projects/k3s-local/configs/
# manifests/post-start.yaml).
set -euo pipefail

if [ "$(uname -s)" != "Linux" ]; then
  echo "RKE2 is Linux-only; run this on the target Linux host (or inside Colima)." >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPOSITORY_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

RKE2_CONFIG="${RKE2_CONFIG:-${SCRIPT_DIR}/rke2-config.yaml}"
CILIUM_MANIFEST="${CILIUM_MANIFEST:-${REPOSITORY_ROOT}/kubernetes/bootstrap/rke2-cilium.yaml}"

RKE2_MANIFESTS_DIR="/var/lib/rancher/rke2/server/manifests"
RKE2_KUBECONFIG="/etc/rancher/rke2/rke2.yaml"
KUBECTL="/var/lib/rancher/rke2/bin/kubectl"
LOCAL_PATH_VERSION="v0.0.30"

echo "[rke2] teardown: removing any previous k3s/RKE2 install and CNI state"
for helper in \
  /usr/local/bin/k3s-killall.sh \
  /usr/local/bin/k3s-uninstall.sh \
  /usr/local/bin/k3s-agent-uninstall.sh \
  /usr/local/bin/rke2-killall.sh \
  /usr/local/bin/rke2-uninstall.sh \
  /usr/local/bin/rke2-agent-uninstall.sh; do
  if [ -x "${helper}" ]; then "${helper}" || true; fi
done
systemctl disable --now k3s k3s-agent rke2-server rke2-agent 2>/dev/null || true
rm -rf /etc/rancher/k3s /var/lib/rancher/k3s
rm -rf /etc/rancher/rke2 /var/lib/rancher/rke2
rm -f /usr/local/bin/kubectl
rm -rf /etc/cni/net.d/* /var/lib/cni /run/flannel /var/run/cilium /run/cilium || true

echo "[rke2] kernel modules and sysctl for Cilium"
modprobe br_netfilter 2>/dev/null || true
modprobe overlay 2>/dev/null || true
cat >/etc/modules-load.d/rke2-cilium.conf <<'EOF'
br_netfilter
overlay
EOF
cat >/etc/sysctl.d/99-rke2-cilium.conf <<'EOF'
net.bridge.bridge-nf-call-iptables = 1
net.bridge.bridge-nf-call-ip6tables = 1
net.ipv4.ip_forward = 1
net.ipv4.conf.all.forwarding = 1
EOF
sysctl --system >/dev/null

echo "[rke2] writing server config and Cilium bootstrap manifest"
install -d -m 0755 /etc/rancher/rke2 "${RKE2_MANIFESTS_DIR}"
install -m 0644 "${RKE2_CONFIG}" /etc/rancher/rke2/config.yaml
install -m 0644 "${CILIUM_MANIFEST}" "${RKE2_MANIFESTS_DIR}/rke2-cilium.yaml"

echo "[rke2] installing RKE2 server (stable channel)"
curl -sfL https://get.rke2.io | INSTALL_RKE2_CHANNEL=stable sh -
systemctl enable rke2-server.service
systemctl restart rke2-server.service

echo "[rke2] waiting for the kubeconfig and API server"
for _ in $(seq 1 120); do
  if [ -f "${RKE2_KUBECONFIG}" ]; then break; fi
  sleep 2
done
ln -sf /var/lib/rancher/rke2/bin/kubectl /usr/local/bin/kubectl
until "${KUBECTL}" --kubeconfig "${RKE2_KUBECONFIG}" get --raw /readyz >/dev/null 2>&1; do
  sleep 5
done

# RKE2 ships no local-path StorageClass (k3s did, and Kind provided one), but
# the repository's PVCs (applications/sqlite, applications/voice) rely on a
# default StorageClass. Install Rancher's local-path-provisioner and make it the
# default, the RKE2 equivalent of Kind's "standard" class.
echo "[rke2] installing Rancher local-path-provisioner as the default StorageClass"
"${KUBECTL}" --kubeconfig "${RKE2_KUBECONFIG}" apply \
  -f "https://raw.githubusercontent.com/rancher/local-path-provisioner/${LOCAL_PATH_VERSION}/deploy/local-path-storage.yaml"
"${KUBECTL}" --kubeconfig "${RKE2_KUBECONFIG}" -n local-path-storage \
  wait --for=condition=Available deployment/local-path-provisioner --timeout=180s || true
"${KUBECTL}" --kubeconfig "${RKE2_KUBECONFIG}" patch storageclass local-path \
  -p '{"metadata":{"annotations":{"storageclass.kubernetes.io/is-default-class":"true"}}}' || true

echo "[rke2] done: kubeconfig at ${RKE2_KUBECONFIG}"
