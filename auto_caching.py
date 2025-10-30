#!/usr/bin/env python3
"""
auto_caching.py
Self-monitoring popularity-aware cleaner for MicroK8s with real disk compaction.

Features
---------
- Monitors disk usage and triggers cleanup when above threshold.
- Evicts least-popular services first (popularity read from a JSON file).
- Safely deletes: Deployment, Service, container images, PVCs, and logs.
- Runs post-cleanup compaction to reclaim visible disk space.
- Fully auditable logging and dry-run mode.

Usage examples
--------------
python3 auto_caching.py --once --dry-run
sudo python3 auto_caching.py --once
sudo python3 auto_caching.py --loop
"""

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
from datetime import datetime
from typing import Dict, List, Tuple

# ======== CONFIGURATION ========
NAMESPACE = "default"
DISK_THRESHOLD = 70       # Start cleaning at 70% usage
DISK_SAFE_LIMIT = 60      # Stop cleaning below 60%
CHECK_INTERVAL = 300      # 5 minutes
CONTAINERD_DIR = "/var/snap/microk8s/common/var/lib/containerd"
DEFAULT_POPULARITY_FILE = "./popularity.json"

PROTECTED_SERVICES = {
    "kubernetes-server", "socket-server", "kube-dns", "metrics-server"
}

REGISTRY_ALLOW_PREFIXES = (
    "docker.io/iasfalk/",
    "localhost:32000/",
    "myregistry/",
)

SYSTEM_IMAGE_PREFIXES = (
    "docker.io/calico/",
    "docker.io/coredns/",
    "docker.io/cdkbot/",
    "registry.k8s.io/ingress-nginx/",
    "registry.k8s.io/metrics-server/",
    "registry.k8s.io/pause:",
    "docker.io/library/registry:",
)

JOURNAL_VACUUM_AGE = "2d"
LOG_FILE = "./auto_cache_monitor.log"
# ===============================


# ---------- Utilities ----------
def log(msg: str):
    ts = datetime.now().isoformat(timespec="seconds")
    line = f"[{ts}] {msg}"
    print(line)
    try:
        with open(LOG_FILE, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


def run(cmd: str, check=False, dry=False) -> str:
    disp = ("DRYRUN  " if dry else "") + cmd
    log(disp)
    if dry:
        return ""
    res = subprocess.run(shlex.split(cmd), capture_output=True, text=True)
    if check and res.returncode != 0:
        log(f"[ERR] {cmd}\n{res.stderr.strip()}")
        raise RuntimeError(res.stderr.strip())
    return (res.stdout or "").strip()


def get_root_usage_percent() -> int:
    out = subprocess.getoutput("df / | tail -1 | awk '{print $5}'").strip()
    return int(out.strip('%')) if out.endswith('%') else int(out)


def get_containerd_usage_mib() -> int:
    out = subprocess.getoutput(f"sudo du -sm {CONTAINERD_DIR}")
    m = re.search(r"(\d+)", out)
    return int(m.group(1)) if m else 0


def sum_image_sizes_mib() -> float:
    out = subprocess.getoutput("sudo microk8s ctr images ls")
    vals = [float(x) for x in re.findall(r"(\d+(?:\.\d+)?) MiB", out)]
    return sum(vals) if vals else 0.0


def list_deployments() -> List[str]:
    out = subprocess.getoutput(f"sudo microk8s kubectl get deploy -n {NAMESPACE} -o name")
    names = []
    for line in out.splitlines():
        base = line.strip().split('/')[-1]
        if base.endswith("-deployment"):
            names.append(base.removesuffix("-deployment"))
    return sorted(set(names))


def list_services() -> List[str]:
    out = subprocess.getoutput(f"sudo microk8s kubectl get svc -n {NAMESPACE} -o name")
    names = []
    for line in out.splitlines():
        base = line.strip().split('/')[-1]
        if base.endswith("-service"):
            names.append(base.removesuffix("-service"))
    return sorted(set(names))
# -------------------------------


# ---------- Popularity ----------
def load_popularity(path: str) -> Dict[str, float]:
    if not os.path.exists(path):
        log(f"[WARN] Popularity file not found: {path}. Treating all as low popularity (0.0).")
        return {}
    try:
        with open(path) as f:
            data = json.load(f)
        return {str(k): float(v) for k, v in data.items()}
    except Exception as e:
        log(f"[ERR] Failed to read popularity file {path}: {e}.")
        return {}


def choose_eviction_order(popularity: Dict[str, float], running_svcs: List[str]) -> List[str]:
    scored = []
    for svc in running_svcs:
        if svc in PROTECTED_SERVICES:
            continue
        score = float(popularity.get(svc, 0.0))
        scored.append((svc, score))
    scored.sort(key=lambda x: x[1])  # lowest popularity first
    return [s for s, _ in scored]
# -------------------------------


# ---------- Cleanup Steps ----------
def verify_service_exists(svc: str) -> bool:
    pods = subprocess.getoutput(f"sudo microk8s kubectl get pods -n {NAMESPACE} | grep {svc} || true")
    svcs = subprocess.getoutput(f"sudo microk8s kubectl get svc -n {NAMESPACE} | grep {svc} || true")
    imgs = subprocess.getoutput(f"sudo microk8s ctr images ls -q | grep -i {svc} || true")
    found = any([pods.strip(), svcs.strip(), imgs.strip()])
    log(f"Verify '{svc}': pods={'Y' if pods.strip() else 'N'}, svc={'Y' if svcs.strip() else 'N'}, images={'Y' if imgs.strip() else 'N'}")
    return found


def image_refs_for_service(svc: str) -> List[str]:
    out = subprocess.getoutput("sudo microk8s ctr images ls -q")
    refs = []
    for ref in out.splitlines():
        r = ref.strip()
        if not r:
            continue
        if re.search(rf"{re.escape(svc)}(?::|@)", r, re.IGNORECASE) is None:
            continue
        if not any(r.startswith(p) for p in REGISTRY_ALLOW_PREFIXES):
            continue
        if any(r.startswith(p) for p in SYSTEM_IMAGE_PREFIXES):
            continue
        refs.append(r)
    return sorted(set(refs))


def delete_k8s_objects(svc: str, dry=False):
    if svc in PROTECTED_SERVICES:
        log(f"[SKIP] {svc} is protected.")
        return
    run(f"sudo microk8s kubectl delete deployment {svc}-deployment -n {NAMESPACE} --ignore-not-found", dry=dry)
    run(f"sudo microk8s kubectl delete svc {svc}-service -n {NAMESPACE} --ignore-not-found", dry=dry)


def delete_images_for_service(svc: str, dry=False) -> int:
    refs = image_refs_for_service(svc)
    if not refs:
        log(f"No images found for '{svc}'.")
        return 0
    for ref in refs:
        run(f"sudo microk8s ctr images rm {ref}", dry=dry)
    return len(refs)


def prune_containerd(dry=False):
    run("sudo microk8s ctr images prune", dry=dry)
    run("sudo microk8s ctr content prune", dry=dry)


def delete_related_pvcs(svc: str, dry=False) -> int:
    out = subprocess.getoutput(f"sudo microk8s kubectl get pvc -n {NAMESPACE} -o name")
    count = 0
    for line in out.splitlines():
        name = line.strip().split('/')[-1]
        if svc in name:
            run(f"sudo microk8s kubectl delete pvc {name} -n {NAMESPACE}", dry=dry)
            count += 1
    return count


def vacuum_logs_and_tmp(dry=False):
    run(f"sudo journalctl --vacuum-time={JOURNAL_VACUUM_AGE}", dry=dry)
    run("sudo rm -rf /tmp/* /var/tmp/*", dry=dry)
# ----------------------------------


# ---------- Post-Cleanup Compaction ----------
def restart_containerd(dry=False):
    log("Restarting containerd to compact freed space...")
    run("sudo systemctl restart snap.microk8s.daemon-containerd", dry=dry)
    time.sleep(10)


def prune_old_snap_revisions(dry=False):
    log("Checking for old MicroK8s snap revisions...")
    out = run("sudo snap list --all | grep microk8s || true", dry=dry)
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[2] == "disabled":
            rev = parts[1]
            run(f"sudo snap remove microk8s --revision={rev}", dry=dry)
            log(f"Removed old microk8s revision {rev}")


def delete_unused_pvcs(dry=False):
    log("Deleting unused PVCs (if any)...")
    out = run("sudo microk8s kubectl get pvc -n default --no-headers || true", dry=dry)
    for line in out.splitlines():
        cols = line.split()
        if len(cols) >= 2 and cols[1] != "Bound":
            name = cols[0]
            run(f"sudo microk8s kubectl delete pvc {name} -n default", dry=dry)
            log(f"Deleted unused PVC: {name}")
# ---------------------------------------------


# ---------- Main Cleanup Flow ----------
def cleanup_one_service(svc: str, dry=False):
    if not verify_service_exists(svc):
        log(f"[SKIP] '{svc}' not found.")
        return
    before = get_containerd_usage_mib()
    delete_k8s_objects(svc, dry=dry)
    delete_images_for_service(svc, dry=dry)
    prune_containerd(dry=dry)
    delete_related_pvcs(svc, dry=dry)
    vacuum_logs_and_tmp(dry=dry)
    after = get_containerd_usage_mib()
    freed = max(0, before - after)
    log(f"[RESULT] {svc}: freed ~{freed} MiB in containerd; root usage now {get_root_usage_percent()}%")


def do_cleanup_cycle(popularity_file: str, dry=False):
    root_before = get_root_usage_percent()
    cont_before = get_containerd_usage_mib()
    img_sum_before = sum_image_sizes_mib()

    log("=== CLEANUP CYCLE START ===")
    log(f"Root usage: {root_before}% | Containerd: {cont_before} MiB | ImageSum: {img_sum_before:.1f} MiB")

    running = sorted(set(list_deployments()) | set(list_services()))
    pop = load_popularity(popularity_file)
    eviction_order = choose_eviction_order(pop, running)

    for svc in eviction_order:
        if get_root_usage_percent() < DISK_SAFE_LIMIT:
            break
        cleanup_one_service(svc, dry=dry)

    # --- POST-CLEANUP COMPACTION ---
    log("=== POST-CLEANUP COMPACTION PHASE ===")
    prune_old_snap_revisions(dry=dry)
    delete_unused_pvcs(dry=dry)
    restart_containerd(dry=dry)
    log("Post-cleanup compaction complete; measuring final usage ...")

    root_after = get_root_usage_percent()
    cont_after = get_containerd_usage_mib()
    img_sum_after = sum_image_sizes_mib()

    log("=== CLEANUP CYCLE END ===")
    log(f"Root usage: {root_after}% (Δ {root_before - root_after:+}%) | "
        f"Containerd: {cont_after} MiB (Δ {cont_before - cont_after:+} MiB) | "
        f"ImageSum: {img_sum_after:.1f} MiB (Δ {img_sum_before - img_sum_after:+.1f} MiB)")
# --------------------------------------


# ---------- Main ----------
def main():
    global DISK_THRESHOLD, DISK_SAFE_LIMIT, CHECK_INTERVAL

    ap = argparse.ArgumentParser(description="Self-monitoring popularity-aware cleaner for MicroK8s.")
    ap.add_argument("--loop", action="store_true", help="Run forever, checking periodically.")
    ap.add_argument("--once", action="store_true", help="Run a single cleanup cycle.")
    ap.add_argument("--dry-run", action="store_true", help="Show actions without making changes.")
    ap.add_argument("--popularity-file", default=DEFAULT_POPULARITY_FILE)
    ap.add_argument("--threshold", type=int, default=DISK_THRESHOLD)
    ap.add_argument("--safe-limit", type=int, default=DISK_SAFE_LIMIT)
    ap.add_argument("--interval", type=int, default=CHECK_INTERVAL)
    args = ap.parse_args()

    DISK_THRESHOLD = args.threshold
    DISK_SAFE_LIMIT = args.safe_limit
    CHECK_INTERVAL = args.interval

    log("=== auto_cache_monitor starting ===")
    log(f"threshold={DISK_THRESHOLD}% safe_limit={DISK_SAFE_LIMIT}% interval={CHECK_INTERVAL}s dry_run={args.dry_run}")
    log(f"namespace={NAMESPACE} popularity_file={args.popularity_file}")

    if args.once:
        usage = get_root_usage_percent()
        log(f"Root usage now: {usage}%")
        if usage >= DISK_THRESHOLD:
            do_cleanup_cycle(args.popularity_file, dry=args.dry_run)
        else:
            log("Below threshold. Nothing to do.")
        return

    if args.loop:
        while True:
            try:
                usage = get_root_usage_percent()
                log(f"[MONITOR] root usage={usage}% (threshold={DISK_THRESHOLD}%)")
                if usage >= DISK_THRESHOLD:
                    do_cleanup_cycle(args.popularity_file, dry=args.dry_run)
                time.sleep(CHECK_INTERVAL)
            except KeyboardInterrupt:
                log("KeyboardInterrupt — exiting.")
                break
            except Exception as e:
                log(f"[ERROR] {e}")
                time.sleep(min(60, CHECK_INTERVAL))
        return

    ap.print_help()


if __name__ == "__main__":
    main()
