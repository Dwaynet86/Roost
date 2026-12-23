"""Sign a firmware image with ROOST_SIGNING_KEY (used by the release build)."""
import os
import re
import sys
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

header = Path(__file__).resolve().parent.parent / "firmware" / "src" / "signing_key.h"
embedded = "".join(re.findall(r'"([^"]*)"', header.read_text())).replace("\\n", "\n")
if not embedded:
    sys.exit("signing_key.h is empty: run tools/make_signing_key.py and commit it.")
if not os.environ.get("ROOST_SIGNING_KEY"):
    sys.exit("The ROOST_SIGNING_KEY secret is not set.")

key = serialization.load_pem_private_key(os.environ["ROOST_SIGNING_KEY"].encode(), None)
public = key.public_key().public_bytes(serialization.Encoding.PEM,
                                       serialization.PublicFormat.SubjectPublicKeyInfo)
if public.decode().strip() != embedded.strip():
    sys.exit("ROOST_SIGNING_KEY does not match signing_key.h.")

image = Path(sys.argv[1])
Path(f"{image}.sig").write_bytes(key.sign(image.read_bytes(), ec.ECDSA(hashes.SHA256())))
print(f"signed {image}")
