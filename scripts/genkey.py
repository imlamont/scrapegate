"""Create an API key and add its hash to config/keys.yaml.

usage: python scripts/genkey.py <name> [full|free]
The plaintext key is printed once; only its sha256 is stored.
"""

import hashlib
import secrets
import sys
from pathlib import Path

import yaml

path = Path(__file__).resolve().parent.parent / "config" / "keys.yaml"
if len(sys.argv) < 2 or (len(sys.argv) > 2 and sys.argv[2] not in ("full", "free")):
    sys.exit(__doc__)
name, policy = sys.argv[1], (sys.argv[2] if len(sys.argv) > 2 else "full")
data = yaml.safe_load(path.read_text()) if path.exists() else None
data = data or {"keys": []}
if any(k["name"] == name for k in data["keys"]):
    sys.exit(f"a key named {name!r} already exists in {path}")
key = "sg_" + secrets.token_urlsafe(32)
data["keys"].append({"name": name, "policy": policy, "sha256": hashlib.sha256(key.encode()).hexdigest()})
path.write_text(yaml.safe_dump(data, sort_keys=False))
path.chmod(0o600)
print(key)
