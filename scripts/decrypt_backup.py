from __future__ import annotations

import getpass
import hashlib
import hmac
import os
from pathlib import Path
import sys

import pyaes

_MAGIC = b"KRBK1"


def decrypt_backup_bytes(blob: bytes, password: str) -> bytes:
    if len(blob) < len(_MAGIC) + 16 + 16 + 32 or not blob.startswith(_MAGIC):
        raise ValueError("Invalid KoeRelay encrypted backup header")
    salt = blob[len(_MAGIC) : len(_MAGIC) + 16]
    nonce = blob[len(_MAGIC) + 16 : len(_MAGIC) + 32]
    mac_expected = blob[-32:]
    ciphertext = blob[len(_MAGIC) + 32 : -32]

    key_mat = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 120_000, dklen=64)
    enc_key, mac_key = key_mat[:32], key_mat[32:]
    mac_actual = hmac.new(mac_key, _MAGIC + salt + nonce + ciphertext, hashlib.sha256).digest()
    if not hmac.compare_digest(mac_actual, mac_expected):
        raise ValueError("Decryption failed: wrong backup_password or corrupted file")

    aes = pyaes.AESModeOfOperationCTR(enc_key, pyaes.Counter(int.from_bytes(nonce, "big")))
    return aes.decrypt(ciphertext)


def main() -> None:
    args = [a for a in sys.argv[1:] if a != "--force"]
    force = "--force" in sys.argv[1:]
    if not args:
        print("Usage: python scripts/decrypt_backup.py [--force] <backup.krbak> [output.zip]", file=sys.stderr)
        sys.exit(2)
    src = Path(args[0])
    dst = Path(args[1]) if len(args) >= 2 else src.with_suffix(".zip")
    if dst.exists() and not force:
        print(f"Refusing to overwrite existing file {dst}; pass --force to overwrite.", file=sys.stderr)
        sys.exit(1)
    pw = getpass.getpass("Backup password: ")
    plain = decrypt_backup_bytes(src.read_bytes(), pw)
    dst.write_bytes(plain)
    if os.name == "posix":
        os.chmod(dst, 0o600)
    print(f"Decrypted backup written to {dst} ({len(plain)} bytes)")


if __name__ == "__main__":
    main()
