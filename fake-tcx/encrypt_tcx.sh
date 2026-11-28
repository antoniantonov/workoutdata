#!/bin/sh
# Encrypt or decrypt only the TCX files directly beside this script; keep sources.
# Requires python3 and cryptography (included in requirements.txt).
# Usage: ./encrypt_tcx.sh encrypt|decrypt
# Reads keys/ beside this script; key files are never generated or overwritten.
# keys/key.hex: 128 hex characters (a random 512-bit master key, not a password).
# keys/iv.hex: 24 hex characters (a 96-bit seed, not a shared GCM nonce).
# Decryption needs only key.hex; it reads the IV seed from each .tcx.ecr header.
# Decryption removes .ecr from the output filename.
# Both modes refuse to overwrite existing destinations.
# Back up the keys securely; never commit the keys/ folder.
#
# Format: "TCXECR\x01" (7 bytes), random salt (32), IV seed (12),
# then AES-256-GCM ciphertext with its 16-byte authentication tag.
# HKDF-SHA256(master key, salt, info=b"tcx-ecr-v1" + IV seed) produces
# 44 bytes: a 32-byte AES key followed by a 12-byte nonce.
# The entire header is authenticated as AAD. Security is at most 256 bits.

set -eu
umask 077

usage() {
    printf 'Usage: %s encrypt|decrypt\n' "$0" >&2
    printf 'Reads keys/key.hex and (for encryption) keys/iv.hex beside this script.\n' >&2
    exit 2
}

case "${1:-}" in
    encrypt|decrypt) [ "$#" -eq 1 ] || usage ;;
    *) usage ;;
esac

SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)

exec python3 - "$SCRIPT_DIR" "$@" <<'PY'
import os
from pathlib import Path
import re
import sys
import tempfile

try:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
except ImportError:
    sys.exit("Missing dependency: activate a Python environment with cryptography installed.")


def read_hex_file(path, length):
    try:
        value = path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        sys.exit(f"Cannot read keys/{path.name}; supply or restore the saved key file.")
    if not re.fullmatch(r"[0-9a-fA-F]{%d}" % length, value):
        sys.exit(f"keys/{path.name} must contain exactly {length} hexadecimal characters.")
    return bytes.fromhex(value)


def derive_material(master_key, salt, iv_seed):
    return HKDF(
        algorithm=hashes.SHA256(),
        length=44,
        salt=salt,
        info=b"tcx-ecr-v1" + iv_seed,
    ).derive(master_key)


def write_output(destination, payload):
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=destination.parent, prefix=".tcx-ecr-", delete=False
        ) as output:
            temporary_path = Path(output.name)
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        # Publish complete output atomically, without replacing an existing path.
        os.link(temporary_path, destination)
    finally:
        if temporary_path is not None:
            temporary_path.unlink()


def encrypt_file(source, destination, master_key, iv_seed):
    salt = os.urandom(32)
    header = b"TCXECR\x01" + salt + iv_seed
    material = derive_material(master_key, salt, iv_seed)
    ciphertext = AESGCM(material[:32]).encrypt(
        material[32:], source.read_bytes(), header
    )
    write_output(destination, header + ciphertext)


def decrypt_file(source, destination, master_key):
    payload = source.read_bytes()
    if len(payload) < 67 or not payload.startswith(b"TCXECR\x01"):
        raise ValueError("Invalid or unsupported .ecr file format")
    header = payload[:51]
    material = derive_material(master_key, header[7:39], header[39:51])
    try:
        plaintext = AESGCM(material[:32]).decrypt(
            material[32:], payload[51:], header
        )
    except InvalidTag:
        raise ValueError("Authentication failed: wrong key or damaged .ecr file") from None
    write_output(destination, plaintext)


def main():
    directory = Path(sys.argv[1])
    mode = sys.argv[2]
    master_key = read_hex_file(directory / "keys" / "key.hex", 128)
    iv_seed = (
        read_hex_file(directory / "keys" / "iv.hex", 24)
        if mode == "encrypt"
        else None
    )
    suffix = ".tcx" if mode == "encrypt" else ".tcx.ecr"
    files = sorted(
        path
        for path in directory.iterdir()
        if path.name.lower().endswith(suffix)
        and not path.is_symlink()
        and path.is_file()
    )
    destinations = [
        path.with_name(path.name + ".ecr" if mode == "encrypt" else path.name[:-4])
        for path in files
    ]
    if any(os.path.lexists(path) for path in destinations):
        sys.exit(f"A destination already exists; no files were {mode}ed.")
    if not files:
        print(f"No {suffix} files found beside the script.")
        return

    completed = 0
    operation = "Encryption" if mode == "encrypt" else "Decryption"
    try:
        for source, destination in zip(files, destinations):
            if mode == "encrypt":
                encrypt_file(source, destination, master_key, iv_seed)
            else:
                decrypt_file(source, destination, master_key)
            completed += 1
    except (OSError, ValueError, OverflowError) as error:
        sys.exit(
            f"{operation} stopped after {completed} file(s): {error}. "
            "Source files and completed outputs were retained."
        )
    print(f"{mode.capitalize()}ed {completed} TCX file(s). Source files were retained.")


if __name__ == "__main__":
    main()
PY
