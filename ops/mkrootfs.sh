#!/usr/bin/env bash
# Build the base root filesystem that every triage job copies.
#
# Why a copy instead of a container image: the sandbox is a bwrap user namespace, and
# it needs a real root tree so `apt-get install` works. One prepared tree, copied per
# job (reflink where the filesystem supports it), deleted when the job ends. This runs
# once on the VM, as root, and never again unless you want to rebuild it.
#
#   sudo ops/mkrootfs.sh [/var/lib/keikan/rootfs]
#
# Size after install: ~350 MB. Per-job copy: the same, transient. Keep at least
# 1.5 GB free (sandbox.min_free_mb) or the worker will refuse to copy it and triage
# will fall back to read/grep only.
set -euo pipefail

ROOTFS="${1:-/var/lib/keikan/rootfs}"
RELEASE="${DEBIAN_RELEASE:-bookworm}"
MIRROR="${DEBIAN_MIRROR:-http://deb.debian.org/debian}"

if [[ $EUID -ne 0 ]]; then
  echo "must run as root (debootstrap)" >&2
  exit 1
fi

command -v debootstrap >/dev/null || {
  echo "installing debootstrap"
  apt-get update -qq && apt-get install -y -qq debootstrap
}

if [[ -d "$ROOTFS" && -n "$(ls -A "$ROOTFS" 2>/dev/null)" ]]; then
  echo "$ROOTFS already exists; refusing to overwrite. Remove it first." >&2
  exit 1
fi

# minbase + the tools a triage agent reaches for first. Everything else is an
# `apt-get install` away, which is the whole point of giving it a root tree.
debootstrap --variant=minbase --include=ca-certificates,curl,git,python3,python3-pip,python3-venv,unzip,xz-utils,less,ripgrep \
  "$RELEASE" "$ROOTFS" "$MIRROR"

# The sandbox runs as uid 0 inside a user namespace mapped to the keikan user, so the
# host must own the tree.
chown -R keikan:keikan "$ROOTFS" 2>/dev/null || true

cat >"$ROOTFS/etc/resolv.conf" <<'EOF'
# Replaced by a bind mount from the host when agent.bash_net is enabled.
nameserver 1.1.1.1
EOF

du -sh "$ROOTFS"
echo "done. verify with: sudo -u keikan bwrap --bind $ROOTFS / --proc /proc --dev /dev /bin/sh -c 'python3 --version'"
