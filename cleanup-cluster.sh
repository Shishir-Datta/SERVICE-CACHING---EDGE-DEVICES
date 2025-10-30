set -e

REMOTE_USER="ubuntu"
USED_FILE="/home/${REMOTE_USER}/used_images.txt"
DRYRUN=${DRYRUN:-false}
LOGFILE="/home/${REMOTE_USER}/cleanup_$(date +%F_%H-%M).log"

# === COLORS ===
GREEN="\033[1;32m"
YELLOW="\033[1;33m"
RED="\033[1;31m"
NC="\033[0m"

# === LOG HELPERS ===
log()   { echo -e "${GREEN}[$(date +'%H:%M:%S')]${NC} $*" | tee -a "$LOGFILE"; }
warn()  { echo -e "${YELLOW}[$(date +'%H:%M:%S')] [WARN]${NC} $*" | tee -a "$LOGFILE"; }
error() { echo -e "${RED}[$(date +'%H:%M:%S')] [ERR]${NC} $*" | tee -a "$LOGFILE"; }

get_disk_usage() {
    df -h / | tail -1 | awk '{print $5}'
}

# === 1️⃣ AUTO-DETECT WORKERS ===
log "Discovering worker node IPs from MicroK8s..."
WORKERS=($(sudo microk8s kubectl get nodes -o wide --no-headers | awk '!/control/ {print $6}'))
if [ ${#WORKERS[@]} -eq 0 ]; then
    error "No worker nodes found. Exiting."
    exit 1
fi
log "Detected workers: ${WORKERS[*]}"

# === 2️⃣ EXPORT USED IMAGES ===
log "Exporting list of images used by running pods..."
sudo microk8s kubectl get pods -A -o jsonpath="{range .items[*]}{range .spec.containers[*]}{.image}{'\n'}{end}{end}" \
  | sort -u > "$USED_FILE" || warn "Failed to export pod image list – cluster may be unavailable."

log "Saved used image list to $USED_FILE"
head -n 5 "$USED_FILE" | tee -a "$LOGFILE"

# === 3️⃣ COLLECT LOCAL IMAGES ===
log "Collecting all containerd images on control node..."
ALL_IMAGES=$(sudo microk8s ctr images ls -q | sort -u)
USED_IMAGES=$(cat "$USED_FILE")

log "Disk usage BEFORE cleanup: $(get_disk_usage)"

# === 4️⃣ REMOVE UNUSED IMAGES (CONTROL NODE) ===
log "Identifying unused images..."
for img in $ALL_IMAGES; do
    # Skip critical system components
    if echo "$img" | grep -Eq 'calico|coredns|metrics-server|nginx|pause|hostpath-provisioner|kubernetes_client'; then
        warn "Skipping protected system image: $img"
 continue
    fi

    # Remove if not used
    if ! echo "$USED_IMAGES" | grep -qx "$img"; then
        log "→ Removing unused image: $img"
        if [ "$DRYRUN" = false ]; then
            sudo microk8s ctr images rm "$img" >> "$LOGFILE" 2>&1 || warn "Failed to remove $img"
        else
            warn "DRYRUN: would remove $img"
        fi
    fi
done

log "Local cleanup finished on control node."

# === 5️⃣ REMOTE CLEANUP ON WORKERS WITH TIMEOUTS & DEBUG LOGGING ===
for node_ip in "${WORKERS[@]}"; do
    log "Syncing $USED_FILE to $node_ip..."
    if ! $TIMEOUT_CMD scp -o ConnectTimeout=10 -o StrictHostKeyChecking=no "$USED_FILE" ${REMOTE_USER}@"$node_ip":~/used_images.txt >> "$LOGFILE" 2>&1; then
        warn "Timeout or failure while syncing to $node_ip"
        continue
    fi

    log "Running cleanup remotely on $node_ip..."

    {
        $TIMEOUT_CMD ssh -o ConnectTimeout=10 -o StrictHostKeyChecking=no ${REMOTE_USER}@"$node_ip" "bash -s" <<'EOF'
set +e
USED_FILE="/home/ubuntu/used_images.txt"
USED_IMAGES=$(cat "$USED_FILE")
ALL_IMAGES=$(sudo microk8s ctr images ls -q | sort -u)

get_disk_usage() {
    df -h / | tail -1 | awk '{print $5}'
}
get_overlayfs_usage() {
    sudo du -sh /var/snap/microk8s/common/var/lib/containerd/io.containerd.snapshotter.v1.overlayfs 2>/dev/null | awk '{print $1}'
}

BEFORE_DISK=$(get_disk_usage)
BEFORE_OVERLAY=$(get_overlayfs_usage)
echo "[INFO] Worker $(hostname): Disk before cleanup $BEFORE_DISK"
echo "[INFO] Worker $(hostname): overlayfs usage before cleanup $BEFORE_OVERLAY"

echo "[INFO] Starting image comparison and cleanup loop..."
for img in $ALL_IMAGES; do
    echo "[DEBUG] Checking image: $img"
    if echo "$img" | grep -Eq 'calico|coredns|metrics-server|nginx|pause|hostpath-provisioner|kubernetes_client'; then
        echo "[WARN] Skipping protected system image: $img"
        continue
    fi
    if ! echo "$USED_IMAGES" | grep -qx "$img"; then
        echo "[INFO] → Removing unused image: $img"
        sudo microk8s ctr images rm "$img" >/dev/null 2>&1 || echo "[WARN] Failed to remove $img"
    fi
done

echo "[INFO] Starting containerd prune sequence..."
sudo microk8s ctr images prune >/dev/null 2>&1 && echo "[DEBUG] Images pruned."
sudo microk8s ctr content prune >/dev/null 2>&1 && echo "[DEBUG] Content pruned."
sudo microk8s ctr snapshot prune >/dev/null 2>&1 && echo "[DEBUG] Snapshots pruned."

echo "[INFO] Restarting containerd service..."
timeout 30 sudo systemctl restart snap.microk8s.daemon-containerd >/dev/null 2>&1 \
    && echo "[INFO] Containerd restarted successfully." \
    || echo "[WARN] Containerd restart timed out or failed."
sleep 3

AFTER_DISK=$(get_disk_usage)
AFTER_OVERLAY=$(get_overlayfs_usage)
echo "[INFO] Worker $(hostname): Disk after cleanup $AFTER_DISK"
echo "[INFO] Worker $(hostname): overlayfs usage after cleanup $AFTER_OVERLAY"
EOF
    } 2>&1 | tee -a "$LOGFILE" || {
        warn "SSH cleanup on $node_ip hung or timed out — moving on."
        continue
    }

    log "[INFO] Cleanup finished on $node_ip at $(date)"
done

