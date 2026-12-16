"""Create an API key and add its hash to config/keys.yaml.

usage: python scripts/genkey.py <name> [full|free] [--rudeness-default N] [--rudeness-max N]
The plaintext key is printed once; only its sha256 is stored.
"""

import argparse
import hashlib
import secrets
import sys
from pathlib import Path

import yaml

path = Path(__file__).resolve().parent.parent / "config" / "keys.yaml"
ap = argparse.ArgumentParser(description="Create an API key.")
ap.add_argument("name")
ap.add_argument("policy", nargs="?", choices=("full", "free"), default="full")
ap.add_argument("--rudeness-default", type=int, choices=range(4), metavar="N",
                help="level used when a request does not ask for one (0 polite .. 3 rude)")
ap.add_argument("--rudeness-max", type=int, choices=range(4), metavar="N",
                help="highest level this key may request (0 polite .. 3 rude)")
args = ap.parse_args()
data = yaml.safe_load(path.read_text()) if path.exists() else None
data = data or {"keys": []}
if any(k["name"] == args.name for k in data["keys"]):
    sys.exit(f"a key named {args.name!r} already exists in {path}")
key = "sg_" + secrets.token_urlsafe(32)
entry = {"name": args.name, "policy": args.policy, "sha256": hashlib.sha256(key.encode()).hexdigest()}
if args.rudeness_default is not None:
    entry["rudeness_default"] = args.rudeness_default
if args.rudeness_max is not None:
    entry["rudeness_max"] = args.rudeness_max
data["keys"].append(entry)
path.write_text(yaml.safe_dump(data, sort_keys=False))
path.chmod(0o600)
print(key)
