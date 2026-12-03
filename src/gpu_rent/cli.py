"""gpu-rent — Provider-agnostic CLI to check live GPU availability, rent, SSH, sync, and terminate cloud GPUs.

Supported providers (auto-detected from standard env vars / local config files — zero secrets in code):
  - Lambda Cloud  (LAMBDA_API_KEY or ~/.lambda_api_key)        — live capacity API
  - RunPod        (RUNPOD_API_KEY or ~/.runpod/config.toml)    — live stock API
  - Vast.ai       (VAST_API_KEY or ~/.vast_api_key)            — live marketplace offers API
  - Modal         (MODAL_TOKEN_ID+SECRET or ~/.modal.toml)     — on-demand serverless catalog
"""
from __future__ import annotations

import argparse
import base64
import getpass
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import __version__

STATE_DIR = Path.home() / ".config" / "gpu-rent"
CREDS_FILE = STATE_DIR / "credentials.json"
DEFAULT_SSH_KEY = Path(os.environ.get("GPU_RENT_SSH_KEY", str(Path.home() / ".ssh" / "id_ed25519")))
USER_AGENT = f"gpu-rent/{__version__}"

LAMBDA_API = "https://cloud.lambdalabs.com/api/v1"
RUNPOD_API = "https://api.runpod.io/graphql"
VAST_API = "https://console.vast.ai/api/v0"

# Modal does not expose a live per-GPU stock endpoint — GPUs are allocated on demand when a job starts.
# Marked clearly as "on-demand (catalog)" so users always distinguish live-checked stock vs catalog estimates.
MODAL_CATALOG = [
    ("T4",        0.59, "T4 (16 GB)"),
    ("L4",        0.80, "L4 (24 GB)"),
    ("A10G",      1.10, "A10G (24 GB)"),
    ("L40S",      1.95, "L40S (48 GB)"),
    ("A100-40GB", 2.10, "A100 (40 GB)"),
    ("A100-80GB", 2.50, "A100 (80 GB)"),
    ("H100",      3.95, "H100 (80 GB)"),
    ("H200",      4.54, "H200 (141 GB)"),
    ("B200",      6.25, "B200 (192 GB)"),
]

SSH_OPTS = [
    "-o", "StrictHostKeyChecking=no",
    "-o", "UserKnownHostsFile=/dev/null",
    "-o", "LogLevel=ERROR",
    "-o", "ServerAliveInterval=30",
]


def die(msg: str, code: int = 1) -> None:
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


def http_json(
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    body: dict | None = None,
    timeout: int = 30,
) -> dict:
    hdrs = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if headers:
        hdrs.update(headers)
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode()
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as e:
        txt = e.read().decode(errors="replace")
        try:
            j = json.loads(txt)
            err = j.get("error", j)
            if isinstance(err, dict):
                msg = f"{err.get('code', e.code)}: {err.get('message', txt)}"
            else:
                msg = f"HTTP {e.code}: {err}"
        except Exception:
            msg = f"HTTP {e.code}: {txt[:300]}"
        die(f"{method} {url} failed: {msg}")
    except urllib.error.URLError as e:
        die(f"{method} {url} network error: {e.reason}")


# ------------------------------------------------------------------ credential storage & discovery (never hardcoded)
def load_creds() -> dict:
    if CREDS_FILE.exists():
        try:
            return json.loads(CREDS_FILE.read_text())
        except Exception:
            return {}
    return {}


def save_creds(creds: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)
    CREDS_FILE.write_text(json.dumps(creds, indent=2) + "\n")
    os.chmod(CREDS_FILE, 0o600)


def read_lambda_key() -> str | None:
    if os.environ.get("LAMBDA_API_KEY"):
        return os.environ["LAMBDA_API_KEY"].strip()
    if load_creds().get("lambda", {}).get("api_key"):
        return load_creds()["lambda"]["api_key"].strip()
    p = Path.home() / ".lambda_api_key"
    return p.read_text().strip() if p.exists() else None


def read_runpod_key() -> str | None:
    if os.environ.get("RUNPOD_API_KEY"):
        return os.environ["RUNPOD_API_KEY"].strip()
    if load_creds().get("runpod", {}).get("api_key"):
        return load_creds()["runpod"]["api_key"].strip()
    p = Path.home() / ".runpod" / "config.toml"
    if p.exists():
        for line in p.read_text().splitlines():
            if line.strip().startswith("apikey"):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None


def read_vast_key() -> str | None:
    if os.environ.get("VAST_API_KEY"):
        return os.environ["VAST_API_KEY"].strip()
    if load_creds().get("vast", {}).get("api_key"):
        return load_creds()["vast"]["api_key"].strip()
    for p in (Path.home() / ".vast_api_key", Path.home() / ".config" / "vastai" / "vast_api_key"):
        if p.exists():
            return p.read_text().strip()
    return None


def has_modal() -> bool:
    return bool(shutil.which("modal")) and (
        (Path.home() / ".modal.toml").exists()
        or bool(os.environ.get("MODAL_TOKEN_ID") and os.environ.get("MODAL_TOKEN_SECRET"))
    )


def cmd_setup(args) -> None:
    provider = args.provider.lower()
    if provider == "modal":
        if not shutil.which("modal"):
            die("Install modal CLI first: uv tool install modal (or pip install modal)")
        if args.token_id and args.token_secret:
            rc = subprocess.call(["modal", "token", "set", "--token-id", args.token_id, "--token-secret", args.token_secret])
            sys.exit(rc)
        print("Running 'modal token new'...")
        sys.exit(subprocess.call(["modal", "token", "new"]))

    api_key = args.apikey
    if not api_key:
        if not sys.stdin.isatty():
            die(f"Pass --apikey <KEY> (or run interactively to be prompted)")
        api_key = getpass.getpass(f"Enter {provider} API key: ").strip()
    if not api_key:
        die("Empty API key.")

    creds = load_creds()
    entry = creds.get(provider, {})
    entry["api_key"] = api_key
    if args.ssh_key:
        entry["ssh_key"] = args.ssh_key
    creds[provider] = entry
    save_creds(creds)
    print(f"Saved {provider} credentials to {CREDS_FILE} (chmod 600).")

    if not args.no_verify:
        print(f"Verifying {provider} connection...", flush=True)
        if provider == "lambda":
            rows = fetch_lambda_live(show_all=False)
            print(f"OK — Lambda Cloud connected ({len(rows)} GPU types with live capacity right now).")
        elif provider == "runpod":
            rows = fetch_runpod_live(show_all=False)
            print(f"OK — RunPod connected ({len(rows)} GPU types with live stock right now).")
        elif provider == "vast":
            rows = fetch_vast_live()
            print(f"OK — Vast.ai connected ({len(rows)} GPU types with live offers right now).")


def lambda_req(method: str, path: str, body: dict | None = None) -> dict:
    key = read_lambda_key()
    if not key:
        die("Lambda API key not found (set LAMBDA_API_KEY or create ~/.lambda_api_key)")
    auth = base64.b64encode(f"{key}:".encode()).decode()
    return http_json(method, LAMBDA_API + path, headers={"Authorization": f"Basic {auth}"}, body=body)


def detect_lambda_ssh_key() -> str:
    """Pick the Lambda SSH key whose public key matches the local ~/.ssh/id_ed25519.pub (or configured key)."""
    explicit = os.environ.get("GPU_RENT_LAMBDA_KEY") or load_creds().get("lambda", {}).get("ssh_key")
    keys = lambda_req("GET", "/ssh-keys").get("data", [])
    if not keys:
        die("No SSH keys registered in Lambda Cloud. Add one at https://cloud.lambdalabs.com/ssh-keys")
    if explicit:
        for k in keys:
            if k["name"] == explicit:
                return k["name"]
    pub_path = Path(str(DEFAULT_SSH_KEY) + ".pub")
    if pub_path.exists():
        local_parts = pub_path.read_text().strip().split()[:2]
        for k in keys:
            if k.get("public_key", "").strip().split()[:2] == local_parts:
                return k["name"]
    return keys[0]["name"]


# ------------------------------------------------------------------ live availability fetchers
def fetch_lambda_live(show_all: bool = False) -> list[dict]:
    if not read_lambda_key():
        return []
    data = lambda_req("GET", "/instance-types").get("data", {})
    rows = []
    for name, info in data.items():
        regs = [r["name"] for r in info.get("regions_with_capacity_available", [])]
        if not regs and not show_all:
            continue
        it = info["instance_type"]
        rows.append({
            "provider": "lambda",
            "id": name,
            "price": it["price_cents_per_hour"] / 100.0,
            "gpu": it["gpu_description"],
            "vcpus": it["specs"]["vcpus"],
            "ram_gb": it["specs"]["memory_gib"],
            "available": bool(regs),
            "availability": f"LIVE ({','.join(regs)})" if regs else "sold out",
            "regions": regs,
            "live_checked": True,
        })
    return rows


def fetch_runpod_live(show_all: bool = False) -> list[dict]:
    key = read_runpod_key()
    if not key:
        return []
    query = """
    query GpuTypes {
      gpuTypes {
        id
        displayName
        memoryInGb
        secureCloud
        communityCloud
        securePrice
        communityPrice
        lowestPrice(input: {gpuCount: 1}) {
          stockStatus
          uninterruptablePrice
          minimumBidPrice
        }
      }
    }
    """
    resp = http_json("POST", f"{RUNPOD_API}?api_key={urllib.parse.quote(key)}", body={"query": query})
    rows = []
    for g in (resp.get("data") or {}).get("gpuTypes") or []:
        lp = g.get("lowestPrice") or {}
        stock = lp.get("stockStatus") or ""
        price = lp.get("uninterruptablePrice") or g.get("communityPrice") or g.get("securePrice") or 0
        avail = stock.lower() in ("high", "medium", "low") and price > 0
        if not avail and not show_all:
            continue
        rows.append({
            "provider": "runpod",
            "id": f"runpod:{g['id']}",
            "price": float(price),
            "gpu": f"{g['displayName']} ({g['memoryInGb']} GB)",
            "vcpus": 0,
            "ram_gb": 0,
            "available": avail,
            "availability": f"LIVE ({stock.lower()} stock)" if avail else "sold out",
            "regions": [stock.lower()] if avail else [],
            "live_checked": True,
        })
    return rows


def fetch_vast_live() -> list[dict]:
    key = read_vast_key()
    if not key:
        return []
    q = json.dumps({
        "rentable": {"eq": True},
        "verified": {"eq": True},
        "num_gpus": {"eq": 1},
        "order": [["dph_total", "asc"]],
        "limit": 40,
    })
    url = f"{VAST_API}/bundles/?q={urllib.parse.quote(q)}"
    resp = http_json("GET", url, headers={"Authorization": f"Bearer {key}"})
    best: dict[str, dict] = {}
    for o in resp.get("offers") or []:
        gpu = o.get("gpu_name") or "GPU"
        price = float(o.get("dph_total") or 0)
        if price <= 0:
            continue
        if gpu not in best or price < best[gpu]["price"]:
            best[gpu] = {
                "provider": "vast",
                "id": f"vast:{o['id']}",
                "price": price,
                "gpu": f"{gpu} ({int(o.get('gpu_ram', 0) / 1024)} GB)",
                "vcpus": int(o.get("cpu_cores_effective") or 0),
                "ram_gb": int((o.get("cpu_ram") or 0) / 1024),
                "available": True,
                "availability": f"LIVE (offer #{o['id']}, {o.get('geolocation') or 'global'})",
                "regions": [o.get("geolocation") or "global"],
                "live_checked": True,
            }
    return list(best.values())


def fetch_modal_catalog() -> list[dict]:
    if not has_modal():
        return []
    return [
        {
            "provider": "modal",
            "id": f"modal:{name}",
            "price": price,
            "gpu": desc,
            "vcpus": 0,
            "ram_gb": 0,
            "available": True,
            "availability": "serverless (no live stock API)",
            "regions": ["serverless"],
            "live_checked": False,
        }
        for name, price, desc in MODAL_CATALOG
    ]


# ------------------------------------------------------------------ commands
def cmd_providers(_args) -> None:
    lk = read_lambda_key()
    rk = read_runpod_key()
    vk = read_vast_key()
    mk = has_modal()
    print(f"lambda : {'configured (live capacity API)' if lk else 'not configured (set LAMBDA_API_KEY or ~/.lambda_api_key)'}")
    if lk:
        try:
            print(f"         ssh key: {detect_lambda_ssh_key()} ({DEFAULT_SSH_KEY})")
        except SystemExit:
            pass
    print(f"runpod : {'configured (live stock API)' if rk else 'not configured (set RUNPOD_API_KEY or ~/.runpod/config.toml)'}")
    print(f"vast   : {'configured (live offers API)' if vk else 'not configured (set VAST_API_KEY or ~/.vast_api_key)'}")
    print(f"modal  : {'configured (serverless on-demand; use --include-serverless to list)' if mk else 'not configured (run modal token new)'}")


def cmd_list(args) -> None:
    rows: list[dict] = []
    if args.provider in (None, "lambda"):
        rows.extend(fetch_lambda_live(show_all=args.all))
    if args.provider in (None, "runpod"):
        rows.extend(fetch_runpod_live(show_all=args.all))
    if args.provider in (None, "vast"):
        rows.extend(fetch_vast_live())
    # Only include Modal's non-live serverless catalog when explicitly requested (--provider modal or --include-serverless)
    if args.provider == "modal" or args.include_serverless:
        rows.extend(fetch_modal_catalog())

    if args.filter:
        flt = args.filter.lower()
        rows = [r for r in rows if flt in r["id"].lower() or flt in r["gpu"].lower() or flt in r["availability"].lower()]

    rows.sort(key=lambda r: (0 if r["available"] else 1, 0 if r["live_checked"] else 1, r["price"], r["id"]))

    if args.json:
        print(json.dumps(rows, indent=2))
        return

    if not rows:
        print("No live GPUs available right now (try --all to see sold-out types, or --include-serverless for Modal).")
        return

    print(f"{'PROVIDER':<8} {'TYPE':<26} {'$/HR':>6}  {'GPU':<28}  {'AVAILABILITY'}")
    print("-" * 100)
    for r in rows:
        print(f"{r['provider']:<8} {r['id']:<26} ${r['price']:5.2f}  {r['gpu']:<28}  {r['availability']}")

    if not args.include_serverless and args.provider is None and has_modal():
        print("\nNote: showing LIVE-verified capacity only. Add --include-serverless (or --provider modal) to also show Modal serverless GPUs.")


def get_lambda_instances() -> list[dict]:
    if not read_lambda_key():
        return []
    return lambda_req("GET", "/instances").get("data", [])


def fetch_lambda_running() -> list[dict]:
    rows = []
    for i in get_lambda_instances():
        it = i.get("instance_type") or {}
        rows.append({
            "provider": "lambda",
            "name": i.get("name") or "-",
            "id": i["id"],
            "status": i.get("status") or "unknown",
            "type": it.get("name") or "-",
            "price": (it.get("price_cents_per_hour") or 0) / 100.0,
            "ip": i.get("ip") or "-",
            "region": (i.get("region") or {}).get("name") or "-",
        })
    return rows


def fetch_runpod_running() -> list[dict]:
    key = read_runpod_key()
    if not key:
        return []
    query = """
    query Myself {
      myself {
        pods {
          id
          name
          desiredStatus
          costPerHr
          machine { gpuDisplayName location }
          runtime {
            uptimeInSeconds
            ports { ip isIpPublic privatePort publicPort }
          }
        }
      }
    }
    """
    resp = http_json("POST", f"{RUNPOD_API}?api_key={urllib.parse.quote(key)}", body={"query": query})
    pods = ((resp.get("data") or {}).get("myself") or {}).get("pods") or []
    rows = []
    for pod in pods:
        status = (pod.get("desiredStatus") or "unknown").lower()
        rt = pod.get("runtime") or {}
        ip = "-"
        for pt in rt.get("ports") or []:
            if pt.get("isIpPublic") and pt.get("ip"):
                ip = pt["ip"]
                break
        mach = pod.get("machine") or {}
        rows.append({
            "provider": "runpod",
            "name": pod.get("name") or "-",
            "id": pod["id"],
            "status": status,
            "type": mach.get("gpuDisplayName") or "pod",
            "price": float(pod.get("costPerHr") or 0.0),
            "ip": ip,
            "region": mach.get("location") or "-",
        })
    return rows


def fetch_vast_running() -> list[dict]:
    key = read_vast_key()
    if not key:
        return []
    resp = http_json("GET", f"{VAST_API}/instances/", headers={"Authorization": f"Bearer {key}"})
    rows = []
    for inst in resp.get("instances") or []:
        rows.append({
            "provider": "vast",
            "name": inst.get("label") or f"vast-{inst.get('id')}",
            "id": str(inst.get("id")),
            "status": inst.get("actual_status") or inst.get("cur_state") or "unknown",
            "type": f"{inst.get('num_gpus', 1)}x {inst.get('gpu_name') or 'GPU'}",
            "price": float(inst.get("dph_total") or 0.0),
            "ip": inst.get("public_ipaddr") or inst.get("ssh_host") or "-",
            "region": inst.get("geolocation") or "-",
        })
    return rows


def fetch_modal_running() -> list[dict]:
    if not has_modal():
        return []
    p = subprocess.run(["modal", "container", "list", "--json"], capture_output=True, text=True)
    if p.returncode == 0 and p.stdout.strip().startswith("["):
        try:
            items = json.loads(p.stdout)
            rows = []
            for c in items:
                rows.append({
                    "provider": "modal",
                    "name": c.get("App Name") or c.get("app_name") or "-",
                    "id": c.get("Container ID") or c.get("container_id") or "-",
                    "status": "running",
                    "type": "modal-container",
                    "price": 0.0,
                    "ip": "-",
                    "region": "serverless",
                })
            return rows
        except json.JSONDecodeError:
            pass
    p = subprocess.run(["modal", "container", "list"], capture_output=True, text=True)
    if p.returncode != 0 or "Active Containers in environment: None" in p.stdout:
        return []
    rows = []
    for line in p.stdout.splitlines():
        if "ta-" in line or "c-" in line:
            parts = [x.strip() for x in line.split("│") if x.strip()]
            if len(parts) >= 2:
                rows.append({
                    "provider": "modal",
                    "name": parts[1],
                    "id": parts[0],
                    "status": "running",
                    "type": "modal-container",
                    "price": 0.0,
                    "ip": "-",
                    "region": "serverless",
                })
    return rows


def fetch_all_running(provider: str | None = None) -> tuple[list[dict], list[str]]:
    """Query every configured provider for currently running GPU instances."""
    rows: list[dict] = []
    checked: list[str] = []
    fetchers = [
        ("lambda", bool(read_lambda_key()), fetch_lambda_running),
        ("runpod", bool(read_runpod_key()), fetch_runpod_running),
        ("vast", bool(read_vast_key()), fetch_vast_running),
        ("modal", has_modal(), fetch_modal_running),
    ]
    for name, configured, fn in fetchers:
        if provider and provider != name:
            continue
        if not configured:
            continue
        checked.append(name)
        try:
            rows.extend(fn())
        except SystemExit as e:
            print(f"warning: failed to query {name}: {e}", file=sys.stderr)
    return rows, checked


def cmd_ps(args) -> None:
    provider = getattr(args, "provider", None)
    rows, checked = fetch_all_running(provider=provider)
    active = [r for r in rows if r["status"] not in ("terminated", "terminating", "exited", "stopped")]
    total_hr = sum(r["price"] for r in active)

    if args.json:
        print(json.dumps({
            "checked_providers": checked,
            "running": rows,
            "active_count": len(active),
            "hourly_burn_usd": round(total_hr, 4),
        }, indent=2))
        return

    if not checked:
        print("No GPU providers configured. Run: gpu-rent setup --provider lambda --apikey <KEY>")
        return

    if not rows:
        print(f"No running GPUs (checked: {', '.join(checked)}). Hourly burn: $0.00/hr")
        return

    print(f"{'PROVIDER':<8} {'NAME':<18} {'ID':<12} {'STATUS':<11} {'TYPE':<22} {'$/HR':>6}  {'IP':<16} {'REGION'}")
    print("-" * 112)
    for r in rows:
        price_str = f"${r['price']:5.2f}" if r["price"] > 0 else "   -  "
        print(
            f"{r['provider']:<8} {r['name'][:18]:<18} {r['id'][:12]:<12} {r['status'][:11]:<11} "
            f"{r['type'][:22]:<22} {price_str:>6}  {r['ip']:<16} {r['region']}"
        )
    print(f"\nChecked: {', '.join(checked)}  |  Active: {len(active)}  |  Burn: ${total_hr:.2f}/hr")


def resolve_lambda_instance(target: str) -> dict:
    insts = get_lambda_instances()
    if not insts:
        die("No running Lambda instances.")
    if target == "-":
        if len(insts) == 1:
            return insts[0]
        die("Multiple instances running; pass a name or id.")
    matches = [
        i for i in insts
        if (i.get("name") == target) or i["id"].startswith(target) or (i.get("ip") == target)
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        die(f"Ambiguous target '{target}': matched {[m.get('name') or m['id'][:8] for m in matches]}")
    die(f"No running instance matching '{target}'. Run 'gpu-rent ps' to see active instances.")


def match_lambda_type(query: str) -> tuple[str, list[str], float]:
    types = fetch_lambda_live(show_all=False)
    q = query.lower().strip()
    for t in types:
        if t["id"].lower() == q:
            return t["id"], t["regions"], t["price"]
    for candidate in (f"gpu_1x_{q}", f"gpu_1x_{q}_pcie", f"gpu_1x_{q}_sxm4", f"gpu_1x_{q}_sxm5"):
        for t in types:
            if t["id"].lower() == candidate:
                return t["id"], t["regions"], t["price"]
    subs = [t for t in types if q in t["id"].lower() or q in t["gpu"].lower()]
    if subs:
        subs.sort(key=lambda r: r["price"])
        return subs[0]["id"], subs[0]["regions"], subs[0]["price"]
    die(f"No live Lambda GPU matching '{query}'. Run 'gpu-rent list' to see current availability.")


def wait_for_lambda_ssh(inst_id: str, timeout: int = 360) -> dict:
    t0 = time.time()
    ip = None
    last_status = None
    while time.time() - t0 < timeout:
        inst = lambda_req("GET", f"/instances/{inst_id}").get("data", {})
        st = inst.get("status")
        if st != last_status:
            print(f"[{int(time.time()-t0):3d}s] status: {st}", flush=True)
            last_status = st
        if st == "active" and inst.get("ip"):
            ip = inst["ip"]
            chk = subprocess.run(
                ["ssh", "-i", str(DEFAULT_SSH_KEY), *SSH_OPTS, "-o", "ConnectTimeout=5",
                 f"ubuntu@{ip}", "echo READY"],
                capture_output=True, text=True,
            )
            if chk.returncode == 0 and "READY" in chk.stdout:
                print(f"[{int(time.time()-t0):3d}s] ssh ready: ubuntu@{ip}", flush=True)
                return inst
        time.sleep(5)
    die(f"Timed out waiting for instance {inst_id} (last status={last_status}, ip={ip})")


def cmd_up_modal(gpu: str, args) -> None:
    if not has_modal():
        die("Modal is not configured. Run 'modal token new' first.")
    img = args.image or "nvidia/cuda:12.4.1-runtime-ubuntu22.04"
    name = args.name or f"gpu-rent-{gpu.lower()}"
    print(f"Launching Modal GPU container ({gpu}, image={img})...", flush=True)
    if args.cmd:
        py = (
            "import modal, subprocess, sys\n"
            f"app = modal.App({name!r})\n"
            f"img = modal.Image.from_registry({img!r}, add_python='3.11')\n"
            f"@app.function(gpu={gpu!r}, image=img, timeout=3600)\n"
            "def run():\n"
            f"    return subprocess.run({args.cmd!r}, shell=True).returncode\n"
            "@app.local_entrypoint()\n"
            "def main():\n"
            "    sys.exit(run.remote())\n"
        )
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = STATE_DIR / f"modal_job_{os.getpid()}.py"
        tmp.write_text(py)
        try:
            sys.exit(subprocess.call(["modal", "run", str(tmp)]))
        finally:
            tmp.unlink(missing_ok=True)
    else:
        sys.exit(subprocess.call(["modal", "shell", "--gpu", gpu, "--image", img]))


def cmd_up(args) -> None:
    gpu = args.gpu
    provider = args.provider
    if ":" in gpu:
        prefix, rest = gpu.split(":", 1)
        if prefix in ("lambda", "modal"):
            provider = prefix
            gpu = rest

    if provider == "modal":
        cmd_up_modal(gpu, args)
        return

    itype, regions, price = match_lambda_type(gpu)
    region = args.region or regions[0]
    if region not in regions:
        die(f"Region '{region}' has no live capacity for {itype}. Available now: {', '.join(regions)}")
    ssh_key = args.ssh_key or detect_lambda_ssh_key()
    name = args.name or f"gpu-{itype.replace('gpu_1x_', '')}-{int(time.time()) % 10000}"

    print(f"Renting Lambda {itype} (${price:.2f}/hr) in {region} as '{name}' (key: {ssh_key})...", flush=True)
    resp = lambda_req("POST", "/instance-operations/launch", {
        "region_name": region,
        "instance_type_name": itype,
        "ssh_key_names": [ssh_key],
        "quantity": 1,
        "name": name,
    })
    ids = resp.get("data", {}).get("instance_ids", [])
    if not ids:
        die(f"Launch returned no instance_ids: {resp}")
    inst_id = ids[0]
    print(f"Launched id={inst_id}", flush=True)

    if args.no_wait:
        return

    inst = wait_for_lambda_ssh(inst_id, timeout=args.timeout)
    ip = inst["ip"]
    print("\nReady:")
    print(f"  name : {name}")
    print(f"  id   : {inst_id}")
    print(f"  ip   : {ip}")
    print(f"  cost : ${price:.2f}/hr")
    print(f"  ssh  : gpu-rent ssh {name}")
    print(f"  stop : gpu-rent down {name}")
    if args.json:
        print(json.dumps({"name": name, "id": inst_id, "ip": ip, "type": itype, "region": region, "price": price}))


def cmd_ssh(args) -> None:
    inst = resolve_lambda_instance(args.target)
    ip = inst.get("ip")
    if not ip:
        die(f"Instance {inst['id']} has no IP yet (status={inst.get('status')})")
    cmd = ["ssh", "-i", str(DEFAULT_SSH_KEY), *SSH_OPTS]
    if args.L:
        for fwd in args.L:
            cmd.extend(["-L", fwd])
    cmd.append(f"ubuntu@{ip}")
    if args.command:
        remote_cmd = args.command
        if remote_cmd and remote_cmd[0] == "--":
            remote_cmd = remote_cmd[1:]
        cmd.extend(remote_cmd)
    os.execvp("ssh", cmd)


def rewrite_remote(spec: str) -> str:
    if ":" not in spec or spec.startswith("/") or spec.startswith("./"):
        return spec
    host, path = spec.split(":", 1)
    if "@" in host:
        return spec
    inst = resolve_lambda_instance(host)
    ip = inst.get("ip")
    if not ip:
        die(f"Instance '{host}' has no IP yet")
    return f"ubuntu@{ip}:{path}"


def cmd_scp(args) -> None:
    src = rewrite_remote(args.src)
    dst = rewrite_remote(args.dst)
    cmd = ["scp", "-r", "-i", str(DEFAULT_SSH_KEY), *SSH_OPTS, src, dst]
    sys.exit(subprocess.call(cmd))


def cmd_down(args) -> None:
    insts = get_lambda_instances()
    if args.all:
        targets = insts
    else:
        if not args.targets:
            die("Specify instance name/id(s) or --all")
        targets = [resolve_lambda_instance(t) for t in args.targets]
    if not targets:
        print("No running instances to terminate.")
        return
    ids = [t["id"] for t in targets]
    names = [f"{t.get('name') or '-'} ({t['id'][:10]})" for t in targets]
    print(f"Terminating: {', '.join(names)}", flush=True)
    lambda_req("POST", "/instance-operations/terminate", {"instance_ids": ids})
    for _ in range(15):
        rem = {i["id"]: i["status"] for i in get_lambda_instances()}
        still = [tid for tid in ids if tid in rem and rem[tid] not in ("terminated", "terminating")]
        if not still:
            break
        time.sleep(2)
    rem_all = get_lambda_instances()
    print(f"Terminated. Remaining active Lambda instances: {len(rem_all)}")
    for i in rem_all:
        print(f"  - {i.get('name') or '-'} ({i['id'][:10]}, {i['status']}, {i['instance_type']['name']})")


def main() -> None:
    p = argparse.ArgumentParser(
        prog="gpu-rent",
        description="Provider-agnostic CLI to check live GPU availability, rent, SSH, copy files, and terminate cloud GPUs.",
    )
    p.add_argument("--version", action="version", version=f"gpu-rent {__version__}")
    sub = p.add_subparsers(dest="subcmd", required=True)

    p_setup = sub.add_parser("setup", aliases=["auth", "login"], help="Add/save API key for a GPU provider")
    p_setup.add_argument("--provider", "-p", required=True, choices=["lambda", "runpod", "vast", "modal"], help="Provider name")
    p_setup.add_argument("--apikey", "--api-key", "-k", dest="apikey", help="API key (omit to enter hidden prompt)")
    p_setup.add_argument("--ssh-key", help="Optional SSH key name on provider (e.g. Lambda)")
    p_setup.add_argument("--token-id", help="Modal token ID (Modal only)")
    p_setup.add_argument("--token-secret", help="Modal token secret (Modal only)")
    p_setup.add_argument("--no-verify", action="store_true", help="Skip live connection test after saving")
    p_setup.set_defaults(func=cmd_setup)

    p_prov = sub.add_parser("providers", help="Show configured GPU providers and credential sources")
    p_prov.set_defaults(func=cmd_providers)

    p_list = sub.add_parser("list", aliases=["ls"], help="List LIVE available GPUs & prices (cheapest first)")
    p_list.add_argument("filter", nargs="?", help="Optional filter (e.g. a10, rtx6000, h100, us-west)")
    p_list.add_argument("--all", action="store_true", help="Also show sold-out instance types")
    p_list.add_argument("--include-serverless", action="store_true", help="Also include Modal serverless GPUs (no live stock API)")
    p_list.add_argument("--provider", choices=["lambda", "runpod", "vast", "modal"], default=None)
    p_list.add_argument("--json", action="store_true")
    p_list.set_defaults(func=cmd_list)

    p_ps = sub.add_parser("ps", aliases=["status", "running", "active"], help="Check all currently running GPUs across all configured providers (+ $/hr burn)")
    p_ps.add_argument("--provider", choices=["lambda", "runpod", "vast", "modal"], default=None, help="Filter to a single provider")
    p_ps.add_argument("--json", action="store_true")
    p_ps.set_defaults(func=cmd_ps)

    p_up = sub.add_parser("up", aliases=["rent", "launch"], help="Rent a live GPU and wait until SSH is ready")
    p_up.add_argument("gpu", help="GPU type or alias (e.g. rtx6000, a10, a6000, h100, modal:L4)")
    p_up.add_argument("--name", "-n", help="Instance name")
    p_up.add_argument("--region", "-r", help="Preferred region")
    p_up.add_argument("--provider", choices=["lambda", "modal"], default=None)
    p_up.add_argument("--ssh-key", help="SSH key name on provider (auto-detected from local ~/.ssh/id_ed25519.pub)")
    p_up.add_argument("--image", help="Container image (Modal only)")
    p_up.add_argument("--cmd", help="One-shot command to run (Modal only)")
    p_up.add_argument("--no-wait", action="store_true", help="Return immediately without waiting for SSH")
    p_up.add_argument("--timeout", type=int, default=360)
    p_up.add_argument("--json", action="store_true")
    p_up.set_defaults(func=cmd_up)

    p_ssh = sub.add_parser("ssh", help="SSH into a rented GPU (or run a remote command)")
    p_ssh.add_argument("target", help="Instance name, id prefix, IP, or '-' if only one is running")
    p_ssh.add_argument("-L", action="append", help="Local port forward, e.g. 8802:localhost:8802")
    p_ssh.add_argument("command", nargs=argparse.REMAINDER, help="Optional remote command")
    p_ssh.set_defaults(func=cmd_ssh)

    p_scp = sub.add_parser("scp", help="Copy files to/from a rented GPU (use name:/path)")
    p_scp.add_argument("src")
    p_scp.add_argument("dst")
    p_scp.set_defaults(func=cmd_scp)

    p_down = sub.add_parser("down", aliases=["rm", "stop", "terminate"], help="Terminate a rented GPU and verify")
    p_down.add_argument("targets", nargs="*", help="Instance name(s) or id(s)")
    p_down.add_argument("--all", action="store_true", help="Terminate ALL running Lambda instances")
    p_down.set_defaults(func=cmd_down)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
