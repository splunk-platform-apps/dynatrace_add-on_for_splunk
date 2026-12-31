"""Read-only, offline compatibility checks against one extracted review app.

Run with: splunk cmd python3.9 scripts/validate_backport_runtime.py APP [--smoke]
Tests bind loopback fixtures only; --smoke prohibits sockets altogether.
"""

import argparse
import configparser
import importlib
from importlib import metadata
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import warnings

ROOT = Path(__file__).resolve().parents[1]
TEST_MODULES = (
    "tests.test_dynatrace_entity_selectors",
    "tests.test_dynatrace_entity_telemetry",
    "tests.test_dynatrace_entity_profile",
    "tests.test_entity_details_measured_replay",
    "tests.test_entity_details_scaling",
    "tests.test_entity_details_integration",
    "tests.test_entity_details_transport",
    "tests.test_entity_details_customer_beta",
    "tests.test_entity_details_run_health",
    "tests.test_entity_details_production_logging",
    "tests.test_dependency_backport_security",
    "tests.test_dependency_backport_tls",
)
# Minimal official Splunk containers have no Git executable/history. Explicit
# class selection keeps runtime coverage without silently skipping replay tests.
TEST_SELECTIONS = (
    *TEST_MODULES,
    "tests.test_entity_details_scaling.PlanningTests",
    "tests.test_entity_details_scaling.CollectorTests",
)
INPUTS = (
    "dynatrace_entity",
    "dynatrace_problem",
    "dynatrace_timeseries_single_metric",
    "dynatrace_timeseries_metrics",
    "dynatrace_api_v2",
    "dynatrace_timeseries_metrics_v2",
    "dynatrace_grail_metrics",
)
RUNTIME_MODULES = (
    "dynatrace_api_v2",
    "grail_client",
    "grail_metrics",
    "util",
    "metrics_util",
    "dynatrace_types",
    "dynatrace_entity_selectors",
    "dynatrace_entity_telemetry",
    "dynatrace_entity_plan",
    "dynatrace_entity_request",
    "dynatrace_entity_collector",
    "dynatrace_entity_transport",
    "dynatrace_entity_scaling_telemetry",
    "dynatrace_entity_run_health",
    "dynatrace_entity_watchdog",
)


def validate_origins(app):
    origins = {}
    for name in RUNTIME_MODULES:
        module = importlib.import_module(name)
        assert module.__file__ is not None, name
        origin = Path(module.__file__).resolve(strict=True)
        assert origin == app / "bin" / (name + ".py"), (name, origin)
        origins[name] = str(origin)
    for name, module in tuple(sys.modules.items()):
        if name.startswith("package.bin.") and getattr(module, "__file__", None):
            raise AssertionError("Repository runtime import during archive validation: " + name)
    return origins


def validate_dependencies(app):
    from packaging.requirements import Requirement
    from packaging.specifiers import SpecifierSet
    from packaging.utils import canonicalize_name

    lock = (ROOT / "package/lib/requirements.txt").read_text().splitlines()
    pins = (
        line.split(" ", 1)[0].split("==")
        for line in lock
        if "==" in line and not line.startswith("#")
    )
    expected = {canonicalize_name(name): version for name, version in pins}
    distributions = tuple(metadata.distributions(path=[str(app / "lib")]))
    actual = {canonicalize_name(dist.metadata["Name"]): dist.version for dist in distributions}
    assert len(actual) == len(distributions), "Duplicate distributions"
    assert actual == expected, (actual, expected)
    runtime = ".".join(map(str, sys.version_info[:3]))
    for dist in distributions:
        assert runtime in SpecifierSet(dist.metadata.get("Requires-Python", "")), dist.metadata[
            "Name"
        ]
        for raw in dist.requires or ():
            req = Requirement(raw)
            if not req.marker or req.marker.evaluate({"extra": ""}):
                assert actual[canonicalize_name(req.name)] in req.specifier, raw
    return actual


def validate_python_declarations(app: Path) -> dict[str, tuple[str, ...]]:
    declarations: dict[str, tuple[str, ...]] = {}
    for filename in ("inputs.conf", "restmap.conf"):
        config = configparser.ConfigParser()
        config.read(app / "default" / filename)
        sections = (
            INPUTS
            if filename == "inputs.conf"
            else tuple(
                section for section in config.sections() if section.startswith("admin_external:")
            )
        )
        if len(sections) != (7 if filename == "inputs.conf" else 10):
            raise ValueError("Unexpected Python entry-point inventory: " + filename)
        for section in sections:
            versions = tuple(
                value.strip() for value in config.get(section, "python.required").split(",")
            )
            if versions != ("3.9", "3.13") or config.get(section, "python.version") != "python3":
                raise ValueError("Unexpected Python declaration: " + section)
            declarations[filename + ":" + section] = versions
    return declarations


def smoke(app):
    from solnlib.log import Logs

    result: dict[str, list[str]] = {"input_schemes": [], "rest_handler_imports": []}
    with tempfile.TemporaryDirectory(prefix="dynatrace-backport-smoke-") as directory:
        Logs.set_context(directory=directory)
        # Only the app-name lookup normally derived from etc/apps is supplied.
        with (
            patch("socket.socket", side_effect=AssertionError("network forbidden")),
            patch("splunktaucclib.rest_handler.endpoint.get_base_app_name", return_value=app.name),
        ):
            for name in INPUTS:
                module = importlib.import_module(name)
                assert getattr(module, "ModInput" + name)().get_scheme().to_xml() is not None
                result["input_schemes"].append(name)
            restmap = configparser.ConfigParser()
            restmap.read(app / "default/restmap.conf")
            for section in restmap.sections():
                if section.startswith("admin_external:"):
                    name = Path(restmap[section]["handlerfile"]).stem
                    importlib.import_module(name)
                    result["rest_handler_imports"].append(name)
    assert len(result["input_schemes"]) == 7
    assert len(result["rest_handler_imports"]) == 10
    print(json.dumps(result), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app", type=Path)
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument(
        "--test-module",
        action="append",
        choices=TEST_SELECTIONS,
        help="Explicit subset, reported as such; default runs the full suite",
    )
    args = parser.parse_args()
    app = args.app.resolve(strict=True)
    paths = tuple(map(str, (app / "lib", app / "bin", ROOT)))
    sys.dont_write_bytecode = True
    sys.path[:0] = paths
    os.environ.update(
        PYTHONPATH=os.pathsep.join(paths), PYTHONDONTWRITEBYTECODE="1", DYNATRACE_TEST_APP=str(app)
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        import requests
        import urllib3
    print(
        json.dumps({"runtime": sys.version, "dependencies": validate_dependencies(app)}), flush=True
    )
    print(json.dumps({"python_declarations": validate_python_declarations(app)}), flush=True)
    # Independently prove imports with no repository on sys.path.
    child_env = dict(os.environ, PYTHONPATH=os.pathsep.join(paths[:2]))
    with tempfile.TemporaryDirectory() as directory:
        # UCC prints a banner outside Splunk. Check paths in the child, not its stdout.
        subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                """
import sys
from pathlib import Path
import requests, urllib3, dynatrace_api_v2

app = Path(sys.argv[1])
for module, folder in ((requests, "lib"), (urllib3, "lib"), (dynatrace_api_v2, "bin")):
    if not Path(module.__file__).resolve().is_relative_to(app / folder):
        raise ImportError(f"Unexpected module origin: {module.__file__}")
""",
                str(app),
            ],
            cwd=directory,
            env=child_env,
            check=True,
            timeout=20,
        )
    if args.smoke:
        smoke(app)
        passed = True
    else:
        validate_origins(app)
        selected = tuple(args.test_module) if args.test_module else TEST_MODULES
        print(
            json.dumps({"test_modules": selected, "full_suite": selected == TEST_MODULES}),
            flush=True,
        )
        suite = unittest.defaultTestLoader.loadTestsFromNames(selected)
        validate_origins(app)
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        print(json.dumps({"runtime_module_origins": validate_origins(app)}), flush=True)
        passed = result.wasSuccessful()
    for module in (requests, urllib3):
        assert str(app / "lib") in module.__file__, module.__file__
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
