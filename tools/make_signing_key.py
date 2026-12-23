"""Create the firmware signing key. Run once, on your own computer."""
import os
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

ROOT = Path(__file__).resolve().parent.parent
PRIVATE = ROOT / "roost_signing_key.pem"
HEADER = ROOT / "firmware" / "src" / "signing_key.h"

if PRIVATE.exists():
    raise SystemExit(f"{PRIVATE} already exists; not overwriting it.")
key = ec.generate_private_key(ec.SECP256R1())
private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
public = key.public_key().public_bytes(serialization.Encoding.PEM,
                                       serialization.PublicFormat.SubjectPublicKeyInfo)
with os.fdopen(os.open(PRIVATE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
    f.write(private)
lines = "\n".join(f'    "{line}\\n"' for line in public.decode().splitlines())
HEADER.write_text("// Public half of the firmware signing key (safe to commit).\n"
                  "#pragma once\n"
                  f"constexpr char SIGNING_PUBLIC_KEY[] =\n{lines};\n")
print(f"""Done.
1. Add the contents of {PRIVATE.name} as the GitHub Actions secret ROOST_SIGNING_KEY.
2. Commit firmware/src/signing_key.h.
3. Back up {PRIVATE.name} somewhere safe. Never commit it.""")
