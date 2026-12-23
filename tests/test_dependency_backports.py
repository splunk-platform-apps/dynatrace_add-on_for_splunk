import base64
import csv
import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
import zipfile
from unittest.mock import patch

from scripts.build_backports import (
    Artifact,
    digest,
    fetch,
    inspect_wheel,
    permitted_url,
    replace_exact,
    requirements,
    safe_name,
    sbom,
    unpack,
    validate_members,
    verified_bytes,
    runtime_lock_entries,
    validate_runtime_lock,
    validate_rebuilt_lock,
)
from scripts.verify_backport_archive import validate_file_sets, verify
from scripts.validate_backport_runtime import validate_python_declarations


class BackportBuildTests(unittest.TestCase):
    def test_all_entry_points_declare_the_qualified_dual_runtimes(self):
        root = Path(__file__).resolve().parents[1]
        self.assertEqual(15, len(validate_python_declarations(root / "package")))
        # inputs.conf and restmap.conf declare python.required. UCC's
        # supportedPythonVersion would also write it into inputs.conf.spec,
        # which Splunk 10.0.x rejects with a WARN for every input.
        config = json.loads((root / "globalConfig.json").read_text())
        self.assertNotIn("supportedPythonVersion", config["meta"])

    def test_declaring_only_new_python_does_not_pass_older_runtime_support(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            app = Path(directory)
            (app / "default").mkdir()
            for name in ("inputs.conf", "restmap.conf"):
                text = (root / "package/default" / name).read_text()
                (app / "default" / name).write_text(text.replace("3.9,3.13", "3.13"))
            with self.assertRaisesRegex(ValueError, "Python declaration"):
                validate_python_declarations(app)

    def test_committed_lock_contains_complete_manifest_inventory(self):
        root = Path(__file__).resolve().parents[1]
        manifest = json.loads((root / "dependencies/backports/manifest.json").read_text())
        text = (root / "package/lib/requirements.txt").read_text()
        validate_runtime_lock(manifest, text)
        self.assertEqual(14, len(runtime_lock_entries(text)))
        self.assertEqual("APP_MAINTAINED", manifest["status"])

    def test_lock_rejects_unpinned_missing_extra_duplicate_or_wrong_hash(self):
        manifest = {
            "sources": [{"name": "local", "version": "1+app.1"}],
            "runtime_wheels": [{"name": "public", "version": "2", "sha256": "b" * 64}],
        }
        good = requirements(
            (
                dict(name="local", version="1+app.1", sha256="a" * 64),
                dict(name="public", version="2", sha256="b" * 64),
            )
        )
        validate_runtime_lock(manifest, good)
        for text in (
            "",
            good.replace("public==2", "public>=2"),
            good.replace("public==2", "public==3"),
            good.splitlines()[0],
            good + good,
            good.replace("b" * 64, "c" * 64),
            good + "extra==1 --hash=sha256:" + "c" * 64 + "\n",
            good.replace(" --hash=sha256:" + "a" * 64, ""),
        ):
            with self.subTest(text=text), self.assertRaises(ValueError):
                validate_runtime_lock(manifest, text)

    def test_rebuilt_local_wheel_must_match_committed_hash(self):
        good = requirements((dict(name="Local_pkg", version="1+app.1", sha256="a" * 64),))
        validate_rebuilt_lock("# comment\n" + good, good.replace("Local_pkg", "local-pkg"))
        with self.assertRaisesRegex(ValueError, "Rebuilt runtime wheels"):
            validate_rebuilt_lock(good, good.replace("a" * 64, "b" * 64))

    def test_archive_file_set_rejects_omissions_additions_and_empty_app(self):
        good = frozenset(("bin/input.py", "default/inputs.conf"))
        validate_file_sets(good, good)
        for actual in (frozenset(), frozenset(("bin/input.py",)), good | {"extra"}):
            with self.subTest(actual=actual), self.assertRaises(ValueError):
                validate_file_sets(actual, good)

    def test_explicit_candidate_archive_is_verified_without_version_or_review_path_assumptions(
        self,
    ):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            build = root / ".build/candidate"
            app = build / "app-output/Splunk_TA_Dynatrace"
            (app / "bin").mkdir(parents=True)
            manifest = {"runtime_wheels": []}
            (build / "review-manifest.json").write_text(json.dumps(manifest))
            (app / "dependency-provenance.json").write_text(json.dumps(manifest))
            (app / ".slimignore").write_text("# packaging control, not shipped\n")
            for name in (
                "dynatrace_api_v2",
                "dynatrace_entity",
                "dynatrace_problem",
                "dynatrace_timeseries_single_metric",
                "dynatrace_timeseries_metrics",
                "dynatrace_timeseries_metrics_v2",
            ):
                path = app / "bin" / (name + ".py")
                path.write_text("# fixture\n")
                path.chmod(0o755)
            for omitted in (False, True):
                archive = root / (
                    "missing.tar.gz" if omitted else "Splunk_TA_Dynatrace-9.9.9.tar.gz"
                )
                with tarfile.open(archive, "w:gz") as stream:
                    for path in sorted(app.rglob("*")):
                        if (
                            path.is_file()
                            and path.name != ".slimignore"
                            and not (omitted and path.name == "dynatrace_problem.py")
                        ):
                            stream.add(path, arcname=str(Path(app.name) / path.relative_to(app)))
                with patch("scripts.verify_backport_archive.ROOT", root):
                    if omitted:
                        with self.assertRaisesRegex(ValueError, "file sets differ"):
                            verify(build, archive, app)
                    else:
                        first = verify(build, archive, app)
                        second = verify(build, archive, app)
                        self.assertEqual(7, first["archive_files_identical_to_generated"])
                        self.assertEqual(first["archive_sha256"], second["archive_sha256"])
                        self.assertNotEqual(first["app"], second["app"])

    def test_wheel_integrity_identity_license_and_native_gates(self):
        prefix = "fixture-1.dist-info/"
        good = {
            "fixture.py": b"value = 1\n",
            prefix + "LICENSE": b"test license",
            prefix + "METADATA": b"Name: fixture\nVersion: 1\n",
            prefix + "WHEEL": b"Root-Is-Purelib: true\nTag: py3-none-any\n",
        }
        for issue in (None, "tamper", "native", "license", "identity"):
            with self.subTest(issue=issue), tempfile.TemporaryDirectory() as directory:
                files = dict(good)
                if issue == "native":
                    files["native.so"] = b"binary"
                if issue == "license":
                    del files[prefix + "LICENSE"]
                if issue == "identity":
                    files[prefix + "METADATA"] = b"Name: fixture\nVersion: 2\n"
                record = io.StringIO()
                writer = csv.writer(record)
                for name, value in files.items():
                    checksum = (
                        base64.urlsafe_b64encode(hashlib.sha256(value).digest())
                        .decode()
                        .rstrip("=")
                    )
                    writer.writerow((name, "sha256=" + checksum, len(value)))
                writer.writerow((prefix + "RECORD", "", ""))
                files[prefix + "RECORD"] = record.getvalue().encode()
                if issue == "tamper":
                    files["fixture.py"] = b"changed"
                wheel = Path(directory) / "fixture.whl"
                with zipfile.ZipFile(wheel, "w") as archive:
                    for name, value in files.items():
                        archive.writestr(name, value)
                if issue:
                    with self.assertRaises(ValueError):
                        inspect_wheel(wheel, "fixture", "1")
                else:
                    self.assertEqual("1", inspect_wheel(wheel, "fixture", "1")["version"])

    def test_digest_validation_is_exact(self):
        self.assertEqual(b"fixture", verified_bytes(b"fixture", digest(b"fixture")))
        for expected in ("", "0" * 64, "A" * 64):
            with self.assertRaises(ValueError):
                verified_bytes(b"fixture", expected)

    def test_unsafe_archive_paths_rejected(self):
        for value in (
            "",
            ".",
            "/absolute",
            "../escape",
            "safe/../../escape",
            "C:/escape",
            "safe\\escape",
            "safe\x00escape",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                safe_name(value)
        self.assertEqual("safe/file.py", str(safe_name("safe/file.py")))

    def test_links_devices_duplicates_and_large_archives_rejected(self):
        for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.CHRTYPE, tarfile.FIFOTYPE):
            item = tarfile.TarInfo("root/file")
            item.type = kind
            with self.assertRaises(ValueError):
                validate_members((item,))
        with self.assertRaises(ValueError):
            validate_members((tarfile.TarInfo("root/A"), tarfile.TarInfo("root/a")))
        item = tarfile.TarInfo("root/large")
        item.size = 150_000_001
        with self.assertRaises(ValueError):
            validate_members((item,))

    def test_replacements_require_one_exact_match(self):
        self.assertEqual("a-new-c", replace_exact("a-old-c", "old", "new"))
        for text in ("no match", "old-old"):
            with self.assertRaises(ValueError):
                replace_exact(text, "old", "new")

    def test_lock_is_ordered_hashed_and_rejects_duplicate_names(self):
        first = dict(name="Z_pkg", version="1+local.1", sha256="a" * 64)
        second = dict(name="abc", version="2", sha256="b" * 64)
        self.assertTrue(requirements((first, second)).startswith("abc==2 --hash=sha256:"))
        self.assertIn("Z_pkg==1+local.1", requirements((first,)))
        with self.assertRaises(ValueError):
            requirements((first, dict(first, name="z-pkg")))

    def test_source_urls_are_https_public_and_credential_free(self):
        self.assertTrue(permitted_url("https://files.pythonhosted.org/source.tar.gz"))
        for value in (
            "http://launchpad.net/source",
            "file:///tmp/source",
            "https://user:secret@launchpad.net/source",  # pragma: allowlist secret
            "https://example.org/source",
            "https://launchpad.net:8443/source",
        ):
            self.assertFalse(permitted_url(value))

    def test_download_digest_checked_before_return(self):
        response = io.BytesIO(b"tampered")
        response.url = "https://files.pythonhosted.org/source"
        with patch("scripts.build_backports.urlopen", return_value=response):
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                fetch(Artifact(response.url, digest(b"trusted")))

    def test_single_root_extraction_and_path_escape_rejection(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, valid in (("source/file", True), ("../escape", False)):
                archive = root / ("good.tar" if valid else "bad.tar")
                with tarfile.open(archive, "w") as target:
                    item = tarfile.TarInfo(name)
                    item.size = 4
                    target.addfile(item, io.BytesIO(b"data"))
                if valid:
                    result = unpack(archive, root / "out")
                    self.assertEqual(b"data", (result / "file").read_bytes())
                else:
                    with self.assertRaises(ValueError):
                        unpack(archive, root / "bad")

    def test_sbom_retains_real_package_name_local_version_and_hash(self):
        item = dict(name="urllib3", version="2.6.3+dynatrace.1", sha256="a" * 64)
        component = sbom((item,))["components"][0]
        self.assertEqual("urllib3", component["name"])
        self.assertIn("2.6.3%2Bdynatrace.1", component["purl"])
        self.assertEqual("a" * 64, component["hashes"][0]["content"])


if __name__ == "__main__":
    unittest.main()
