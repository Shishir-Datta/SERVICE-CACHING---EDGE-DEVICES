import yaml
import random
import subprocess

# Path to values.yaml
values_path = "values.yaml"
DISK_THRESHOLD = 85

def get_disk_usage():
    """Return disk usage percent for root filesystem"""
    df_output = subprocess.check_output(["df", "-h", "/"]).decode()
    for line in df_output.splitlines():
        if line.startswith("/"):
            used_str = line.split()[4]  # 5th column = Use%
            return int(used_str.strip("%"))
    return 0

# 1. Get current disk usage
used_percent = get_disk_usage()
print(f"Current disk usage (before decisions): {used_percent}%")

# 2. Load values.yaml
with open(values_path) as f:
    values = yaml.safe_load(f)

# 3. Decide based on popularity and disk availability
decisions = []
for svc in values["caching"]["services"]:
    name = svc["name"]
    size = svc.get("size", 100)  # MB
    popularity = random.random()  # Mock score for now

    print(f"{name}: size={size}MB, popularity={popularity:.2f}")

    if used_percent > DISK_THRESHOLD:
        if size > 300:
            svc["deploy"] = False
            decision = f"Not deploying {name} (disk full)"
        else:
            svc["deploy"] = True
            decision = f"Deploying {name} (small enough)"
    else:
        if popularity > 0.5:
            svc["deploy"] = True
            decision = f"Deploying {name} (popular)"
        else:
            svc["deploy"] = False
            decision = f"Not deploying {name} (low popularity)"

    print(decision)
    decisions.append((name, svc["deploy"]))

# 4. Save updated values.yaml
with open(values_path, "w") as f:
    yaml.safe_dump(values, f)

# 5. Print summary
print("\nFinal deployment decisions:")
for name, deploy in decisions:
    print(f"{name}: deploy={deploy}")

print("\ncaching_engine.py updated values.yaml")

# 6. Apply Helm upgrade
print("\nApplying Helm upgrade...")
subprocess.run(["helm", "upgrade", "caching", "./", "-f", "values.yaml"])

# 7. Show disk usage again (after Helm applied)
used_percent_after = get_disk_usage()
print(f"Current disk usage (after deployment): {used_percent_after}%")
