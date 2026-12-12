import base64
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from scripts.sign_fpk import checksums_json, sign_archive, signing_metadata, verify_fpk


def archive(files):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as package:
        for name, data in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            member.mode = 0o755 if name == "cmd/main" or name.endswith("/cmd/main") else 0o644
            package.addfile(member, io.BytesIO(data))
    return stream.getvalue()


class FpkSigningTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.now = datetime.now(timezone.utc)
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.key_pem = cls.key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
        subject = x509.Name([x509.NameAttribute(NameOID.ORGANIZATION_NAME, "fnOS")])
        cls.certificate = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(subject)
            .public_key(cls.key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(cls.now - timedelta(days=1))
            .not_valid_after(cls.now + timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(True, False, False, False, False, False, False, False, False), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CODE_SIGNING]), critical=False)
            .sign(cls.key, hashes.SHA256())
        )
        cls.cert_pem = cls.certificate.public_bytes(serialization.Encoding.PEM)
        cls.files = {"manifest": b'appname="golden"\n', "cmd/main": b"#!/bin/sh\nexit 0\n"}

    def test_golden_checksum_and_signing_input(self):
        metadata = signing_metadata(self.files, self.key_pem, self.cert_pem, now=self.now)
        self.assertEqual(set(metadata), {
            "META-INF/checksums.json", "META-INF/developer.crt", "META-INF/signature.json"
        })
        checksums = metadata["META-INF/checksums.json"]
        self.assertEqual(checksums,
            b'{"version":1,"hash":"sha256","files":['
            b'{"path":"cmd/main","sha256":"306c6ca7407560340797866e077e053627ad409277d1b9da58106fce4cf717cb"},'
            b'{"path":"manifest","sha256":"c9c1ef6ac201375d24e462a6b9e34c402eaa35d7dc8d4d457390df031309b5f6"}]}'
        )
        signature = json.loads(metadata["META-INF/signature.json"])
        self.assertEqual((signature["version"], signature["algorithm"]), (1, "RSA-SHA256"))
        fingerprint = self.certificate.fingerprint(hashes.SHA256()).hex()
        self.assertEqual(signature["certificate_sha256"], fingerprint)
        prefix = b"FNPACK-SIGNATURE-V1\n" + fingerprint.encode("ascii") + b"\n"
        value = base64.b64decode(signature["signature"], validate=True)
        public_key = self.certificate.public_key()
        public_key.verify(value, prefix + checksums, padding.PKCS1v15(), hashes.SHA256())
        with self.assertRaises(InvalidSignature):
            modified = checksums_json({**self.files, "manifest": b"modified"})
            public_key.verify(value, prefix + modified, padding.PKCS1v15(), hashes.SHA256())

    def test_rejects_mixed_pem_and_mismatched_key(self):
        with self.assertRaisesRegex(ValueError, "only developer and CA certificates"):
            signing_metadata(self.files, self.key_pem, self.cert_pem + self.key_pem, now=self.now)
        other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
        with self.assertRaisesRegex(ValueError, "certificate must match the RSA private key"):
            signing_metadata(self.files, other_key, self.cert_pem, now=self.now)

    def test_certificate_policy_warnings_allow_signing(self):
        valid = signing_metadata(self.files, self.key_pem, self.cert_pem, now=self.now)
        with self.assertLogs("scripts.sign_fpk", level="WARNING") as warnings:
            signed = signing_metadata(
                self.files, self.key_pem, self.cert_pem, platform="FygoOS", now=self.now + timedelta(days=2)
            )
        self.assertIn("validity period", warnings.output[0])
        self.assertIn("expected FygoOS", warnings.output[1])
        self.assertEqual(signed, valid)

        certificate_without_usage = (
            x509.CertificateBuilder()
            .subject_name(self.certificate.subject)
            .issuer_name(self.certificate.subject)
            .public_key(self.key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(self.now - timedelta(days=1))
            .not_valid_after(self.now + timedelta(days=1))
            .sign(self.key, hashes.SHA256())
            .public_bytes(serialization.Encoding.PEM)
        )
        with self.assertLogs("scripts.sign_fpk", level="WARNING") as warnings:
            signed = signing_metadata(self.files, self.key_pem, certificate_without_usage, now=self.now)
        self.assertIn("code signing usage", warnings.output[0])
        self.assertIn("META-INF/signature.json", signed)

    def test_rejects_ambiguous_payload_paths(self):
        for name in ("../outside", "/absolute", "C:/absolute", "config\\file", "e\u0301", "META-INF/existing"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                checksums_json({name: b"value"})

    def test_verify_packed_signature_and_payload(self):
        signed = self.files | signing_metadata(self.files, self.key_pem, self.cert_pem, now=self.now)
        verify_fpk(io.BytesIO(archive(signed)), self.cert_pem)

        signature = json.loads(signed["META-INF/signature.json"])
        raw = base64.b64decode(signature["signature"])
        signature["signature"] = base64.b64encode(bytes([raw[0] ^ 1]) + raw[1:]).decode("ascii")
        for files, error in (
            (signed | {"manifest": b"modified"}, "payload does not match the signed checksums"),
            (signed | {"extra": b"unsigned"}, "payload does not match the signed checksums"),
            (self.files, "missing signing metadata"),
            (signed | {"META-INF/signature.json": json.dumps(signature).encode()}, "Invalid FPK signature"),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                verify_fpk(io.BytesIO(archive(files)), self.cert_pem)

        with self.assertRaisesRegex(ValueError, "differs from the configured certificate"):
            verify_fpk(io.BytesIO(archive(signed)), self.cert_pem + b"\n")
        with self.assertRaises(EOFError):
            verify_fpk(io.BytesIO(archive(signed)[:-8]), self.cert_pem)

    def test_sign_unsigned_archive_preserves_payload_and_permissions(self):
        files = self.files | {"app.tgz": archive({"app/binary": b"fixture"})}
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary, "package.unsigned.fpk")
            output = Path(temporary, "package.fnos.fpk")
            original = archive(files)
            source.write_bytes(original)
            sign_archive(source, output, self.key_pem, self.cert_pem, "fnOS")
            self.assertEqual(source.read_bytes(), original)
            with output.open("rb") as stream:
                verify_fpk(stream, self.cert_pem)
            with tarfile.open(output, "r:gz") as package:
                for name, data in files.items():
                    self.assertEqual(package.extractfile(name).read(), data)
                self.assertEqual(package.getmember("cmd/main").mode, 0o755)

    def test_sign_wrapped_archive_preserves_original_and_payload(self):
        files = self.files | {"app.tgz": archive({"app/binary": b"fixture"})}
        for wrapper in ("package", "node_exporter", "prometheus"):
            with self.subTest(wrapper=wrapper), tempfile.TemporaryDirectory() as temporary:
                source = Path(temporary, "package.tgz")
                output = Path(temporary, "package.fnos.fpk")
                original = archive({f"{wrapper}/{name}": data for name, data in files.items()})
                source.write_bytes(original)
                sign_archive(source, output, self.key_pem, self.cert_pem, "fnOS", wrapper)
                self.assertEqual(source.read_bytes(), original)
                with output.open("rb") as stream:
                    verify_fpk(stream, self.cert_pem)
                with tarfile.open(output) as package:
                    for name, data in files.items():
                        self.assertEqual(package.extractfile(name).read(), data)
                    self.assertEqual(package.getmember("cmd/main").mode, 0o755)
                source.write_bytes(archive({f"{wrapper}/manifest": b"manifest", "app.tgz": b"outside"}))
                with self.assertRaisesRegex(ValueError, "Unexpected entry outside"):
                    sign_archive(source, output, self.key_pem, self.cert_pem, "fnOS", wrapper)

    def test_signed_archive_preserves_large_nested_payload(self):
        import random

        data = archive({"app/binary": random.Random(42).randbytes(768 * 1024 + 17)})
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "unsigned.tgz"
            output = Path(directory) / "signed.fpk"
            source.write_bytes(archive({"package/manifest": self.files["manifest"],
                                        "package/app.tgz": data}))
            sign_archive(source, output, self.key_pem, self.cert_pem, "fnOS", "package")
            with tarfile.open(output, "r:gz") as signed:
                self.assertEqual(signed.extractfile("app.tgz").read(), data)
            with output.open("rb") as stream:
                verify_fpk(stream, self.cert_pem)

    def test_rejects_non_root_layout_and_existing_metadata(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary, "package.unsigned.fpk")
            output = Path(temporary, "package.fnos.fpk")
            for files, error in (
                ({"package/manifest": b"nested", "package/app.tgz": b"foo"}, "at the root"),
                (self.files | {"META-INF/signature.json": b"existing"}, "Invalid signed payload path"),
            ):
                with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                    source.write_bytes(archive(files))
                    sign_archive(source, output, self.key_pem, self.cert_pem, "fnOS")
                self.assertEqual(set(Path(temporary).iterdir()), {source})
