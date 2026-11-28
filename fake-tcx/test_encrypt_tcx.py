"""Exercise the shell entry point using disposable TCX files, never real workouts."""

import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF


@pytest.fixture
def encryption_script(tmp_path):
    directory = tmp_path / "fake tcx"
    directory.mkdir()
    script = directory / "encrypt_tcx.sh"
    shutil.copyfile(
        Path(__file__).resolve().parents[1] / "fake-tcx" / "encrypt_tcx.sh",
        script,
    )
    keys = directory / "keys"
    keys.mkdir(mode=0o700)
    for name, size in (("key.hex", 64), ("iv.hex", 12)):
        key_file = keys / name
        key_file.write_text(os.urandom(size).hex() + "\n", encoding="ascii")
        key_file.chmod(0o600)
    return script


def read_master_key(script):
    return bytes.fromhex((script.parent / "keys" / "key.hex").read_text())


def run_script(script, *arguments):
    env = os.environ.copy()
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env["PATH"]
    return subprocess.run(
        ["sh", str(script), *arguments],
        cwd=script.parent.parent,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def decrypt(payload, master_key):
    header = payload[:51]
    material = HKDF(
        algorithm=hashes.SHA256(),
        length=44,
        salt=header[7:39],
        info=b"tcx-ecr-v1" + header[39:51],
    ).derive(master_key)
    return AESGCM(material[:32]).decrypt(material[32:], payload[51:], header)


def test_encrypts_only_sibling_tcx_files(encryption_script):
    directory = encryption_script.parent
    plaintext = b"<TrainingCenterDatabase>test fixture</TrainingCenterDatabase>"
    sources = [directory / "one workout.tcx", directory / "two.TCX"]
    for source in sources:
        source.write_bytes(plaintext)
    (directory / "nested").mkdir()
    nested = directory / "nested" / "ignored.tcx"
    nested.write_bytes(plaintext)
    outside = directory.parent / "outside.tcx"
    outside.write_bytes(plaintext)
    (directory / "linked.tcx").symlink_to(outside)
    (directory / "notes.txt").write_text("not a workout")
    key = read_master_key(encryption_script)

    result = run_script(encryption_script, "encrypt")

    assert result.returncode == 0, result.stderr
    outputs = [source.with_name(source.name + ".ecr") for source in sources]
    assert set(directory.parent.rglob("*.ecr")) == set(outputs)
    payloads = [output.read_bytes() for output in outputs]
    assert payloads[0] != payloads[1]
    for source, output, payload in zip(sources, outputs, payloads):
        assert source.read_bytes() == plaintext
        assert decrypt(payload, key) == plaintext
        assert stat.S_IMODE(output.stat().st_mode) == 0o600
    assert nested.read_bytes() == outside.read_bytes() == plaintext
    assert not list(directory.glob(".tcx-ecr-*"))

    for output in outputs:
        output.unlink()
    repeated = run_script(encryption_script, "encrypt")
    assert repeated.returncode == 0, repeated.stderr
    for output, previous in zip(outputs, payloads):
        assert output.read_bytes() != previous
        assert decrypt(output.read_bytes(), key) == plaintext


def test_encryption_detects_tampering_and_wrong_keys(encryption_script):
    source = encryption_script.parent / "workout.tcx"
    source.write_bytes(b"<TrainingCenterDatabase />")
    key = read_master_key(encryption_script)
    result = run_script(encryption_script, "encrypt")
    assert result.returncode == 0, result.stderr
    payload = source.with_name(source.name + ".ecr").read_bytes()

    with pytest.raises(InvalidTag):
        decrypt(payload, os.urandom(64))
    for position in (0, 7, 39, 51, len(payload) - 1):
        modified = bytearray(payload)
        modified[position] ^= 1
        with pytest.raises(InvalidTag):
            decrypt(bytes(modified), key)


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        ["unknown"],
        ["encrypt", "extra"],
        ["decrypt", "extra"],
    ],
)
def test_rejects_invalid_arguments_without_writing(encryption_script, arguments):
    source = encryption_script.parent / "workout.tcx"
    source.write_bytes(b"fixture")

    result = run_script(encryption_script, *arguments)

    assert result.returncode != 0
    assert not list(encryption_script.parent.glob("*.ecr"))
    assert source.read_bytes() == b"fixture"


@pytest.mark.parametrize(
    "mode,filename,contents",
    [
        ("encrypt", "key.hex", None),
        ("encrypt", "key.hex", b"ab" * 32),
        ("encrypt", "key.hex", b"ab" * 65),
        ("encrypt", "key.hex", b"zz" * 64),
        ("encrypt", "key.hex", b"\xff" * 128),
        ("encrypt", "iv.hex", None),
        ("encrypt", "iv.hex", b"cd" * 16),
        ("encrypt", "iv.hex", b" " * 24),
        ("decrypt", "key.hex", None),
        ("decrypt", "key.hex", b"zz" * 64),
    ],
)
def test_rejects_invalid_key_files_without_writing(
    encryption_script, mode, filename, contents
):
    directory = encryption_script.parent
    source = directory / ("workout.tcx" if mode == "encrypt" else "workout.tcx.ecr")
    destination = directory / (
        "workout.tcx.ecr" if mode == "encrypt" else "workout.tcx"
    )
    source.write_bytes(b"fixture")
    key_file = directory / "keys" / filename
    if contents is None:
        key_file.unlink()
    else:
        key_file.write_bytes(contents)

    result = run_script(encryption_script, mode)

    assert result.returncode != 0
    assert f"keys/{filename}" in result.stderr
    assert not destination.exists()
    assert source.read_bytes() == b"fixture"
    assert not list(directory.glob(".tcx-ecr-*"))
    if contents is None:
        assert not key_file.exists()
    else:
        assert key_file.read_bytes() == contents


@pytest.mark.parametrize("symlink", [False, True])
@pytest.mark.parametrize("mode", ["encrypt", "decrypt"])
def test_existing_destination_aborts_whole_batch(encryption_script, symlink, mode):
    directory = encryption_script.parent
    input_suffix = ".tcx" if mode == "encrypt" else ".tcx.ecr"
    output_suffix = ".tcx.ecr" if mode == "encrypt" else ".tcx"
    (directory / ("a" + input_suffix)).write_bytes(b"first")
    (directory / ("b" + input_suffix)).write_bytes(b"second")
    existing = directory / ("b" + output_suffix)
    if symlink:
        existing.symlink_to(directory / "missing")
    else:
        existing.write_bytes(b"do not overwrite")

    result = run_script(encryption_script, mode)

    assert result.returncode != 0
    assert "destination already exists" in result.stderr
    assert not (directory / ("a" + output_suffix)).exists()
    if symlink:
        assert existing.is_symlink()
        assert not (directory / "missing").exists()
    else:
        assert existing.read_bytes() == b"do not overwrite"
    assert not list(directory.glob(".tcx-ecr-*"))


@pytest.fixture
def encrypted_workout(encryption_script):
    source = encryption_script.parent / "one workout.TCX"
    plaintext = b"<TrainingCenterDatabase>test fixture</TrainingCenterDatabase>"
    source.write_bytes(plaintext)
    key = read_master_key(encryption_script)
    result = run_script(encryption_script, "encrypt")
    assert result.returncode == 0, result.stderr
    source.unlink()
    return source.with_name(source.name + ".ecr"), plaintext, key


def test_decrypts_only_sibling_tcx_ecr_files(encryption_script, encrypted_workout):
    encrypted, plaintext, key = encrypted_workout
    payload = encrypted.read_bytes()
    directory = encryption_script.parent
    nested = directory / "nested"
    nested.mkdir()
    (nested / "ignored.tcx.ecr").write_bytes(payload)
    outside = directory.parent / "outside.tcx.ecr"
    outside.write_bytes(payload)
    (directory / "linked.tcx.ecr").symlink_to(outside)
    (directory / "notes.ecr").write_bytes(b"not a workout")
    (directory / "keys" / "iv.hex").unlink()

    result = run_script(encryption_script, "decrypt")

    assert result.returncode == 0, result.stderr
    restored = encrypted.with_suffix("")
    assert restored.read_bytes() == plaintext
    assert stat.S_IMODE(restored.stat().st_mode) == 0o600
    assert encrypted.read_bytes() == payload
    assert read_master_key(encryption_script) == key
    assert not (directory / "keys" / "iv.hex").exists()
    assert set(directory.parent.rglob("*.TCX")) == {restored}
    assert not list(directory.parent.rglob("*.tcx"))
    assert not list(directory.glob(".tcx-ecr-*"))


@pytest.mark.parametrize(
    "corruption",
    ["wrong-key", "header", "salt", "iv", "ciphertext", "tag", "truncated", "empty"],
)
def test_decryption_failure_writes_no_plaintext(
    encryption_script, encrypted_workout, corruption
):
    encrypted, _, _ = encrypted_workout
    payload = bytearray(encrypted.read_bytes())
    if corruption == "wrong-key":
        (encryption_script.parent / "keys" / "key.hex").write_text(
            os.urandom(64).hex(), encoding="ascii"
        )
    elif corruption == "truncated":
        payload = payload[:60]
    elif corruption == "empty":
        payload = bytearray()
    else:
        position = {"header": 6, "salt": 7, "iv": 39, "ciphertext": 51, "tag": -1}
        payload[position[corruption]] ^= 1
    encrypted.write_bytes(payload)

    result = run_script(encryption_script, "decrypt")

    assert result.returncode != 0
    expected_error = (
        "Invalid or unsupported"
        if corruption in {"header", "truncated", "empty"}
        else "Authentication failed"
    )
    assert expected_error in result.stderr
    assert not encrypted.with_suffix("").exists()
    assert encrypted.read_bytes() == payload
    assert not list(encryption_script.parent.glob(".tcx-ecr-*"))
