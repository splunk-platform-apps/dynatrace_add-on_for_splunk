import unittest

from scripts.verify_backport_signatures import (
    checked_bytes,
    signed_patch_checksum,
    verify_publication,
    verify_status,
)


class SignatureValidationTests(unittest.TestCase):
    def test_valid_status_requires_expected_fingerprint_and_strong_hash(self):
        fingerprint = "A" * 40
        status = (
            f"[GNUPG:] VALIDSIG {fingerprint} 2026-10-22 1792670400 0 4 0 1 10 01 {fingerprint}\n"
        )
        self.assertEqual(fingerprint, verify_status(status, fingerprint)["signing_fingerprint"])
        without_primary = status.rsplit(" ", 1)[0] + "\n"
        self.assertEqual(
            fingerprint, verify_status(without_primary, fingerprint)["primary_fingerprint"]
        )
        for invalid in (
            status + status,
            status + "[GNUPG:] EXPKEYSIG fixture\n",
            status.replace(" 10 ", " 2 "),
            "",
            "[GNUPG:] GOODSIG fixture",
        ):
            with self.subTest(status=invalid), self.assertRaises(ValueError):
                verify_status(invalid, fingerprint)
        with self.assertRaises(ValueError):
            verify_status(status, "B" * 40)

    def test_signed_checksum_section_is_exact_and_unambiguous(self):
        row = " " + "a" * 64 + " 42 source.debian.tar.xz\n"
        text = "Source: fixture\nChecksums-Sha256:\n" + row + "Files:\n unrelated\n"
        self.assertEqual(("a" * 64, 42), signed_patch_checksum(text, "source.debian.tar.xz"))
        for invalid in (
            text.replace("Files:", "Checksums-Sha256:"),
            text.replace(row, row + row),
            text.replace("42 ", "bad "),
            text.replace("source.debian", "other.debian"),
        ):
            with self.subTest(text=invalid), self.assertRaises(ValueError):
                signed_patch_checksum(invalid, "source.debian.tar.xz")

    def test_archive_bytes_must_match_the_reviewed_digest(self):
        with self.assertRaises(ValueError):
            checked_bytes(b"tampered", "a" * 64)

    def test_publication_cannot_substitute_archive_version_or_signer(self):
        spec = {"name": "fixture", "version": "1"}
        good = {
            "source_package_name": "fixture",
            "source_package_version": "1",
            "package_signer_link": "signer",
            "status": "Published",
            "archive_link": "https://api.launchpad.net/1.0/ubuntu/+archive/primary",
        }
        verify_publication(good, spec, "signer")
        for key in good:
            with self.subTest(key=key), self.assertRaises(ValueError):
                verify_publication(dict(good, **{key: "wrong"}), spec, "signer")


if __name__ == "__main__":
    unittest.main()
