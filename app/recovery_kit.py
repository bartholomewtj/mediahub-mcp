"""Offline passphrase-encrypted Emergency Recovery Kit for MediaHub.

Bundles <MEDIAHUB_HOME>/{stack.env,secrets.env,rclone.conf,vpn.env} (whichever exist)
into a compact authenticated-encrypted archive using PBKDF2-HMAC-SHA256 (600,000
iterations) and AES-256-GCM (via `cryptography`, already required by `mcp`).

Never accepts a passphrase on the command line, never echoes passphrases, and never
prints secret file contents.

    python -m app.recovery_kit create [--home DIR] [--out FILE]
    python -m app.recovery_kit verify FILE
    python -m app.recovery_kit restore [--home DIR] [--force] FILE
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import io
import os
import struct
import sys
import tarfile
from datetime import datetime
from pathlib import Path
from typing import Callable

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app import jsonstore

MAGIC = b"MHRK01\x00\x00"
HEADER_FMT = ">8sI16s12s"
HEADER_LEN = struct.calcsize(HEADER_FMT)
DEFAULT_ITERATIONS = 600_000
MIN_ITERATIONS = 100_000

BUNDLE_FILES = ("stack.env", "secrets.env", "rclone.conf", "vpn.env")
SECRET_FILES = frozenset({"secrets.env", "rclone.conf", "vpn.env"})


class RecoveryKitError(RuntimeError):
    """Safe user-facing error (never carries secrets or passphrases)."""


def _derive_key(passphrase: str, salt: bytes, iterations: int) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", passphrase.encode("utf-8"), salt, iterations, dklen=32)


def encrypt_bytes(plaintext: bytes, passphrase: str, *, iterations: int = DEFAULT_ITERATIONS) -> bytes:
    if not passphrase:
        raise RecoveryKitError("Passphrase cannot be empty.")
    if iterations < MIN_ITERATIONS:
        raise RecoveryKitError(f"PBKDF2 iterations must be at least {MIN_ITERATIONS}.")
    salt = os.urandom(16)
    nonce = os.urandom(12)
    header = struct.pack(HEADER_FMT, MAGIC, iterations, salt, nonce)
    key = _derive_key(passphrase, salt, iterations)
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, header)
    return header + ciphertext


def decrypt_bytes(blob: bytes, passphrase: str) -> bytes:
    if not passphrase:
        raise RecoveryKitError("Passphrase cannot be empty.")
    if len(blob) < HEADER_LEN + 16:
        raise RecoveryKitError("Invalid or truncated recovery kit archive.")
    magic, iterations, salt, nonce = struct.unpack(HEADER_FMT, blob[:HEADER_LEN])
    if magic != MAGIC:
        raise RecoveryKitError("Unrecognized recovery kit format.")
    if iterations < MIN_ITERATIONS:
        raise RecoveryKitError("Recovery kit KDF iteration count is below the allowed minimum.")
    key = _derive_key(passphrase, salt, iterations)
    try:
        return AESGCM(key).decrypt(nonce, blob[HEADER_LEN:], blob[:HEADER_LEN])
    except InvalidTag as exc:
        raise RecoveryKitError("Wrong passphrase or corrupted recovery kit archive.") from exc


def _pack_files(files: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in files:
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = 0o600 if name in SECRET_FILES else 0o644
            info.mtime = 0
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _unpack_and_validate(tar_gz_bytes: bytes) -> list[tuple[str, bytes]]:
    out: list[tuple[str, bytes]] = []
    seen: set[str] = set()
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_gz_bytes), mode="r:gz") as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    raise RecoveryKitError(f"Refusing non-regular archive entry: {member.name}")
                clean = member.name.lstrip("./")
                if "/" in clean or "\\" in clean or ".." in clean or clean not in BUNDLE_FILES:
                    raise RecoveryKitError(f"Refusing unexpected archive entry: {member.name}")
                if clean in seen:
                    raise RecoveryKitError(f"Duplicate archive entry: {clean}")
                f = tf.extractfile(member)
                if f is None:
                    raise RecoveryKitError(f"Could not read archive entry: {clean}")
                data = f.read()
                seen.add(clean)
                out.append((clean, data))
    except tarfile.TarError as exc:
        raise RecoveryKitError("Corrupted inner tar archive in recovery kit.") from exc
    if not out:
        raise RecoveryKitError("Recovery kit contains no recognized MediaHub files.")
    return out


def create_kit(
    mh_home: Path,
    out_path: Path,
    passphrase: str,
    *,
    iterations: int = DEFAULT_ITERATIONS,
) -> list[tuple[str, int]]:
    files: list[tuple[str, bytes]] = []
    for name in BUNDLE_FILES:
        p = mh_home / name
        if p.is_file():
            files.append((name, p.read_bytes()))
    if not files:
        raise RecoveryKitError(f"No MediaHub config or secret files found in {mh_home}.")
    payload = _pack_files(files)
    encrypted = encrypt_bytes(payload, passphrase, iterations=iterations)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    jsonstore.write_atomic(out_path, encrypted, new_mode=0o600)
    return [(name, len(data)) for name, data in files]


def verify_kit(archive_path: Path, passphrase: str) -> list[tuple[str, int]]:
    if not archive_path.is_file():
        raise RecoveryKitError(f"Recovery kit not found: {archive_path}")
    plaintext = decrypt_bytes(archive_path.read_bytes(), passphrase)
    files = _unpack_and_validate(plaintext)
    return [(name, len(data)) for name, data in files]


def restore_kit(
    archive_path: Path,
    mh_home: Path,
    passphrase: str,
    *,
    force: bool = False,
    confirm_overwrite: Callable[[list[str]], bool] | None = None,
) -> list[str]:
    if not archive_path.is_file():
        raise RecoveryKitError(f"Recovery kit not found: {archive_path}")
    plaintext = decrypt_bytes(archive_path.read_bytes(), passphrase)
    files = _unpack_and_validate(plaintext)

    existing = [name for name, _ in files if (mh_home / name).exists()]
    if existing and not force:
        if confirm_overwrite is not None:
            if not confirm_overwrite(existing):
                raise RecoveryKitError("Aborted; existing files left untouched.")
        else:
            raise RecoveryKitError(
                f"Existing file(s) would be overwritten ({', '.join(existing)}); pass --force to overwrite."
            )

    mh_home.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        try:
            os.chmod(mh_home, 0o700)
        except OSError:
            pass

    restored: list[str] = []
    for name, data in files:
        target = mh_home / name
        mode = 0o600 if name in SECRET_FILES else 0o644
        jsonstore.write_atomic(target, data, new_mode=mode)
        if os.name == "posix" and name in SECRET_FILES:
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass
        restored.append(name)
    return restored


def _read_passphrase(confirm: bool) -> str:
    env_file = (os.getenv("RECOVERY_PASSPHRASE_FILE") or "").strip()
    if env_file:
        p = Path(env_file)
        if not p.is_file():
            raise RecoveryKitError(f"RECOVERY_PASSPHRASE_FILE not found: {env_file}")
        pw = p.read_text(encoding="utf-8").rstrip("\r\n")
        if not pw:
            raise RecoveryKitError("RECOVERY_PASSPHRASE_FILE is empty.")
        return pw

    pw = getpass.getpass("Recovery kit passphrase: ")
    if not pw:
        raise RecoveryKitError("Passphrase cannot be empty.")
    if confirm:
        pw2 = getpass.getpass("Confirm recovery kit passphrase: ")
        if pw != pw2:
            raise RecoveryKitError("Passphrases do not match.")
    return pw


def _default_home() -> Path:
    return Path(os.getenv("MEDIAHUB_HOME") or (Path.home() / ".mediahub"))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m app.recovery_kit",
        description="Create, verify, or restore an offline encrypted MediaHub Emergency Recovery Kit.",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_create = sub.add_parser("create", help="Encrypt stack.env, secrets.env, rclone.conf, vpn.env into a recovery kit")
    p_create.add_argument("--home", type=Path, default=None, help="MEDIAHUB_HOME directory")
    p_create.add_argument("--out", type=Path, default=None, help="Output .tar.gz.enc path")

    p_verify = sub.add_parser("verify", help="Verify passphrase and integrity in memory without printing secrets")
    p_verify.add_argument("archive", type=Path, help="Path to recovery kit archive")

    p_restore = sub.add_parser("restore", help="Decrypt recovery kit files into MEDIAHUB_HOME (mode 600 on secrets)")
    p_restore.add_argument("archive", type=Path, help="Path to recovery kit archive")
    p_restore.add_argument("--home", type=Path, default=None, help="MEDIAHUB_HOME directory")
    p_restore.add_argument("--force", action="store_true", help="Overwrite existing files without prompting")

    args = ap.parse_args(argv)
    try:
        if args.cmd == "create":
            mh_home = args.home or _default_home()
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            out_path = args.out or (mh_home / f"mediahub-recovery-kit-{stamp}.tar.gz.enc")
            pw = _read_passphrase(confirm=True)
            entries = create_kit(mh_home, out_path, pw)
            size = out_path.stat().st_size
            names = ", ".join(name for name, _ in entries)
            print(f"Created recovery kit: {out_path} ({size} bytes)")
            print(f"Included: {names}")
            print("Store this file in your password manager or offline USB drive.")
            return 0

        if args.cmd == "verify":
            pw = _read_passphrase(confirm=False)
            entries = verify_kit(args.archive, pw)
            print(f"OK recovery kit verified: {args.archive}")
            for name, size in entries:
                print(f"  {name} ({size} bytes)")
            return 0

        if args.cmd == "restore":
            mh_home = args.home or _default_home()
            non_interactive = bool((os.getenv("RECOVERY_PASSPHRASE_FILE") or "").strip())
            pw = _read_passphrase(confirm=False)

            def _ask(existing: list[str]) -> bool:
                if non_interactive or not sys.stdin.isatty():
                    return False
                try:
                    ans = input(f"Overwrite existing file(s) in {mh_home} ({', '.join(existing)})? [y/N]: ").strip().lower()
                except EOFError:
                    return False
                return ans in ("y", "yes")

            confirm_cb = _ask if (not args.force and not non_interactive and sys.stdin.isatty()) else None
            restored = restore_kit(args.archive, mh_home, pw, force=args.force, confirm_overwrite=confirm_cb)
            print(f"Restored {len(restored)} file(s) into {mh_home}: {', '.join(restored)}")
            return 0
    except RecoveryKitError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
