"""Sign a tar-built FPK with the same metadata format as Live2D Player."""
import argparse
import base64
from contextlib import contextmanager
from datetime import datetime, timezone
import gzip
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import re
import tarfile
import tempfile
import unicodedata

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


METADATA_LIMIT = 10 * 1024 * 1024
CHECKSUMS_PATH = "META-INF/checksums.json"
CERTIFICATE_PATH = "META-INF/developer.crt"
SIGNATURE_PATH = "META-INF/signature.json"
logger = logging.getLogger(__name__)
CERTIFICATE_CHAIN = re.compile(
    rb"(?:\s*-----BEGIN CERTIFICATE-----\r?\n[A-Za-z0-9+/=\r\n]+-----END CERTIFICATE-----)+\s*"
)


def compact_json(data):
    # Match Go encoding/json's escaping as well as its compact layout.
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    for char in "<>&\u2028\u2029":
        text = text.replace(char, f"\\u{ord(char):04x}")
    return text.encode("utf-8")


def validate_payload_path(name):
    parts = name.split("/")
    if (any(part in ("", ".", "..") for part in parts) or parts[0] == "META-INF"
            or "\\" in name or "\0" in name or re.match(r"^[A-Za-z]:", name)
            or not unicodedata.is_normalized("NFC", name)):
        raise ValueError(f"Invalid signed payload path: {name!r}")


def manifest_json(digests):
    entries = []
    for name in sorted(digests, key=lambda name: name.encode("utf-8")):
        validate_payload_path(name)
        entries.append({"path": name, "sha256": digests[name]})
    return compact_json({"version": 1, "hash": "sha256", "files": entries})


def checksums_json(files):
    return manifest_json({name: hashlib.sha256(data).hexdigest() for name, data in files.items()})


def signing_input(fingerprint, checksums):
    return f"FNPACK-SIGNATURE-V1\n{fingerprint}\n".encode("ascii") + checksums


def signature_json(checksums, key, certificate):
    fingerprint = certificate.fingerprint(hashes.SHA256()).hex()
    signature = key.sign(signing_input(fingerprint, checksums), padding.PKCS1v15(), hashes.SHA256())
    return compact_json({
        "version": 1,
        "algorithm": "RSA-SHA256",
        "certificate_sha256": fingerprint,
        "signature": base64.b64encode(signature).decode("ascii"),
    })


def read_signing_certificate(certificate_pem):
    # The entire certificate input is embedded. Accept certificate blocks only.
    if len(certificate_pem) > METADATA_LIMIT or not CERTIFICATE_CHAIN.fullmatch(certificate_pem):
        raise ValueError("Expected a PEM file containing only developer and CA certificates")
    return x509.load_pem_x509_certificates(certificate_pem)[0]


def signing_metadata(files, key_pem, certificate_pem, platform="fnOS", now=None):
    digests = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    return signing_metadata_from_digests(digests, key_pem, certificate_pem, platform, now)


def signing_metadata_from_digests(digests, key_pem, certificate_pem, platform, now=None):
    if platform not in ("fnOS", "FygoOS"):
        raise ValueError("Signing platform must be fnOS or FygoOS")
    leaf = read_signing_certificate(certificate_pem)
    key = serialization.load_pem_private_key(key_pem, password=None)
    public_key = leaf.public_key()
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ValueError("Developer private key must be RSA")
    if not isinstance(public_key, rsa.RSAPublicKey) or key.public_key().public_numbers() != public_key.public_numbers():
        raise ValueError("Developer certificate must match the RSA private key")
    if key.key_size < 2048:
        logger.warning("Developer certificate RSA key has fewer than 2048 bits")

    instant = now if now is not None else datetime.now(timezone.utc)
    if not leaf.not_valid_before_utc <= instant <= leaf.not_valid_after_utc:
        logger.warning("Developer certificate is outside its validity period")

    try:
        if leaf.extensions.get_extension_for_class(x509.BasicConstraints).value.ca:
            logger.warning("The first certificate in the PEM is a CA certificate")
    except x509.ExtensionNotFound:
        pass
    try:
        usage = leaf.extensions.get_extension_for_class(x509.KeyUsage).value
        extended_usage = leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
        allows_code_signing = usage.digital_signature and ExtendedKeyUsageOID.CODE_SIGNING in extended_usage
    except x509.ExtensionNotFound:
        allows_code_signing = False
    if not allows_code_signing:
        logger.warning("Developer certificate lacks digital signature or code signing usage")
    organizations = leaf.subject.get_attributes_for_oid(NameOID.ORGANIZATION_NAME)
    if [organization.value for organization in organizations] != [platform]:
        logger.warning("Developer certificate subject organization differs from the expected %s", platform)

    checksums = manifest_json(digests)
    if len(checksums) > METADATA_LIMIT:
        raise ValueError("FPK checksum metadata exceeds its size limit")
    return {
        CHECKSUMS_PATH: checksums,
        CERTIFICATE_PATH: certificate_pem,
        SIGNATURE_PATH: signature_json(checksums, key, leaf),
    }


def verify_fpk(stream, expected_certificate_pem):
    """Verify the serialized archive against the developer certificate used for this build."""
    metadata_paths = {CHECKSUMS_PATH, CERTIFICATE_PATH, SIGNATURE_PATH}
    metadata = {}
    digests = {}
    seen = set()
    with gzip.GzipFile(fileobj=stream, mode="rb") as compressed:
        with tarfile.open(fileobj=compressed, mode="r:") as package:
            for member in package:
                name = member.name
                if name in seen:
                    raise ValueError(f"Duplicate FPK entry: {name!r}")
                seen.add(name)
                if name == "META-INF" and member.isdir():
                    continue
                if name not in metadata_paths:
                    validate_payload_path(name)
                    if member.isdir():
                        continue
                if member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE):
                    raise ValueError(f"Unsupported FPK entry: {name!r}")
                with package.extractfile(member) as contents:
                    if name in metadata_paths:
                        if member.size > METADATA_LIMIT:
                            raise ValueError("FPK signing metadata exceeds its size limit")
                        metadata[name] = contents.read()
                    else:
                        digest = hashlib.sha256()
                        for chunk in iter(lambda: contents.read(65536), b""):
                            digest.update(chunk)
                        digests[name] = digest.hexdigest()
        # Reading to EOF checks the gzip footer and any bytes after the tar terminator.
        check_archive_tail(compressed)

    if metadata.keys() != metadata_paths:
        raise ValueError("FPK is missing signing metadata")
    if metadata[CERTIFICATE_PATH] != expected_certificate_pem:
        raise ValueError("FPK developer certificate differs from the configured certificate")
    checksums = metadata[CHECKSUMS_PATH]
    if checksums != manifest_json(digests):
        raise ValueError("FPK payload does not match the signed checksums")

    leaf = read_signing_certificate(expected_certificate_pem)
    public_key = leaf.public_key()
    fingerprint = leaf.fingerprint(hashes.SHA256()).hex()
    signature = json.loads(metadata[SIGNATURE_PATH])
    if (not isinstance(public_key, rsa.RSAPublicKey) or not isinstance(signature, dict)
            or signature.get("version") != 1 or signature.get("algorithm") != "RSA-SHA256"
            or signature.get("certificate_sha256") != fingerprint
            or not isinstance(signature.get("signature"), str)):
        raise ValueError("Invalid FPK signature metadata")
    try:
        signed = base64.b64decode(signature["signature"], validate=True)
        public_key.verify(signed, signing_input(fingerprint, checksums), padding.PKCS1v15(), hashes.SHA256())
    except (ValueError, InvalidSignature):
        raise ValueError("Invalid FPK signature") from None


def check_archive_tail(compressed):
    for chunk in iter(lambda: compressed.read(65536), b""):
        if chunk.strip(b"\0"):
            raise ValueError("Unexpected data after the FPK archive")


class HashingReader:
    def __init__(self, stream):
        self.stream = stream
        self.digest = hashlib.sha256()

    def read(self, size):
        data = self.stream.read(size)
        self.digest.update(data)
        return data


def append_signed_payload(source, destination, key_pem, certificate_pem, platform, payload_root):
    # Preserve the tar builder's entries and permissions. Hash large app.tgz files as they are copied.
    digests = {}
    seen = set()
    prefix = f"{payload_root}/" if payload_root else ""
    with gzip.open(source, "rb") as compressed:
        with tarfile.open(fileobj=compressed, mode="r:") as archive:
            for member in archive:
                name = member.name
                if prefix:
                    if name == payload_root and member.isdir():
                        continue
                    if not name.startswith(prefix):
                        raise ValueError(f"Unexpected entry outside {payload_root!r}: {name!r}")
                    name = name.removeprefix(prefix)
                    member = member.replace(name=name)
                validate_payload_path(name)
                if name in seen:
                    raise ValueError(f"Duplicate FPK entry: {name!r}")
                seen.add(name)
                if member.isdir():
                    destination.addfile(member)
                    continue
                if member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE) or member.sparse is not None:
                    raise ValueError(f"Unsupported FPK entry: {name!r}")
                with archive.extractfile(member) as contents:
                    reader = HashingReader(contents)
                    destination.addfile(member, reader)
                    digests[name] = reader.digest.hexdigest()
        check_archive_tail(compressed)
    if not {"manifest", "app.tgz"} <= digests.keys():
        raise ValueError("Expected manifest and app.tgz at the root of the unsigned FPK")

    metadata = signing_metadata_from_digests(digests, key_pem, certificate_pem, platform)
    directory = tarfile.TarInfo("META-INF")
    directory.type, directory.mode = tarfile.DIRTYPE, 0o755
    destination.addfile(directory)
    for name, data in metadata.items():
        member = tarfile.TarInfo(name)
        member.size = len(data)
        destination.addfile(member, io.BytesIO(data))


@contextmanager
def temporary_sibling(path):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
    try:
        yield temporary
    finally:
        temporary.unlink(missing_ok=True)


def sign_archive(source, output, key_pem, certificate_pem, platform, payload_root=""):
    if source.resolve() == output.resolve() or output.suffix != ".fpk":
        raise ValueError("Use a separate .fpk path for the signed output")
    if payload_root:
        validate_payload_path(payload_root)
    with temporary_sibling(output) as package:
        # app.tgz is already compressed. Keep the gzip wrapper without deflating it again.
        with tarfile.open(package, "w:gz", compresslevel=0, copybufsize=256 * 1024) as destination:
            append_signed_payload(source, destination, key_pem, certificate_pem, platform, payload_root)
        with package.open("rb") as stream:
            verify_fpk(stream, certificate_pem)
        package.chmod(0o644)
        os.replace(package, output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--platform", choices=("fnOS", "FygoOS"), required=True)
    parser.add_argument("--key", type=Path, required=True)
    parser.add_argument("--cert", type=Path, required=True)
    parser.add_argument("--payload-root", default="")
    args = parser.parse_args()
    try:
        sign_archive(
            args.source, args.output, args.key.read_bytes(), args.cert.read_bytes(), args.platform, args.payload_root
        )
    except (OSError, EOFError, tarfile.TarError, TypeError, ValueError) as error:
        parser.exit(1, f"FPK signing failed: {error}\n")
    print("Verified FPK signature, developer certificate and payload checksums.")


if __name__ == "__main__":
    logging.basicConfig(format="%(levelname)s: %(message)s")
    main()
