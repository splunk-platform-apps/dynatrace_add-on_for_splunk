SHELL := /bin/bash
.SHELLFLAGS := -eu -o pipefail -c

TA_NAME := Splunk_TA_Dynatrace
PACKAGE_DIR := package
BUILD_DIR := .build
RELEASE_DIR := releases

UV ?= uv
DEV_VENV ?= .venv
DEV_PYTHON ?= $(DEV_VENV)/bin/python
VERSION ?= $(shell sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' globalConfig.json | head -n 1)
UCC_VERSION ?= 6.4.0
UCC_PYTHON ?= $(DEV_PYTHON)
BACKPORT_PYTHON ?= $(DEV_PYTHON)
ADDON_PYTHON ?= $(DEV_PYTHON)
SLIM ?= $(DEV_VENV)/bin/slim

UCC_VENV := $(BUILD_DIR)/ucc-$(UCC_VERSION)
UCC_GEN := $(UCC_VENV)/bin/ucc-gen
MODINPUT_SCRIPTS := dynatrace_api_v2 dynatrace_entity dynatrace_problem dynatrace_timeseries_metrics dynatrace_timeseries_metrics_v2 dynatrace_timeseries_single_metric
MODINPUT_SCRIPT_PATHS := $(addprefix $(PACKAGE_DIR)/bin/,$(addsuffix .py,$(MODINPUT_SCRIPTS)))
PACKAGED_MODINPUT_SCRIPT_PATHS := $(addprefix $(TA_NAME)/bin/,$(addsuffix .py,$(MODINPUT_SCRIPTS)))

FORBIDDEN_ARTIFACT_PATHS := opentelemetry|grpc|(^|/)local/|\.env|\.slimignore|\.uccignore|secret|password|api[_-]?token|auth[_-]?token|dynatrace_entity_profile\.py|(^|/)benchmarks/

.PHONY: help dev-env beta package local-output ucc-build verify-package check-tools check-runtime-pins check-modinput-scripts test clean-build
.PHONY: test-scaling test-offline candidate verify-archive smoke-package
.PHONY: backport-deps backport-review

BUILD_STAMP := $(shell date -u +%Y%m%dT%H%M%SZ)
BACKPORT_DIR ?= $(BUILD_DIR)/package-$(VERSION)-$(BUILD_STAMP)
BACKPORT_INSTALLER_PYTHON = $(BACKPORT_DIR)/toolchain/bin/python
BACKPORT_ABS := $(abspath $(BACKPORT_DIR))
OUTPUT_DIR ?= $(BACKPORT_DIR)/app-output
BUILT_APP := $(OUTPUT_DIR)/$(TA_NAME)
ARTIFACT := $(RELEASE_DIR)/$(TA_NAME)-$(VERSION).tar.gz

help:
	@printf '%s\n' \
		'Build targets:' \
		'  make beta VERSION=2.1.8-beta4      Build, package, and verify a beta tarball.' \
		'  make candidate                      Build and verify archive contents without Splunk.' \
		'  make package ADDON_PYTHON=...       Also smoke-test with the Splunk interpreter.' \
		'  make local-output VERSION=2.1.8     Rebuild output/ for the local Splunk symlink.' \
		'  make verify-package VERSION=...     Verify an existing tarball in releases/.' \
		'  make test-offline TEST_APP=...      Run pytest against a built app.' \
		'  make test                           Run focused entity-selector tests.' \
		'  make backport-review                Same build, retained in a separate review directory.' \
		'' \
		'Important knobs:' \
		'  UCC_VERSION=6.4.0                   UCC used in the private build venv.' \
		'  UCC_PYTHON=.venv/bin/python         Python selector for UCC tooling.' \
		'  BACKPORT_PYTHON=.venv/bin/python    Source/patch builder; Python 3.12+ required.' \
		'  BACKPORT_DIR=.build/<fresh-name>    Immutable dependency/build evidence directory.' \
		'  ADDON_PYTHON=python3.9              Python used to verify the packaged runtime.' \
		'  SLIM=.venv/bin/slim                 Splunk packaging toolkit path.'

dev-env: $(DEV_VENV)/pyvenv.cfg

$(DEV_VENV)/pyvenv.cfg: .python-version
	$(UV) venv --allow-existing --python "$(shell cat .python-version)" "$(DEV_VENV)"

beta:
	@if [[ "$(VERSION)" != *beta* ]]; then \
		echo 'ERROR: beta builds must set VERSION to a beta version, e.g. VERSION=2.1.8-beta3'; \
		exit 2; \
	fi
	@$(MAKE) package VERSION="$(VERSION)"

package: candidate
	@$(MAKE) smoke-package BACKPORT_DIR="$(BACKPORT_DIR)"

candidate: check-tools check-runtime-pins check-package-destination ucc-build
	@mkdir -p "$(RELEASE_DIR)"
	"$(SLIM)" package "$(BUILT_APP)" --output-dir "$(RELEASE_DIR)"
	@$(MAKE) verify-archive VERSION="$(VERSION)" BACKPORT_DIR="$(BACKPORT_DIR)" OUTPUT_DIR="$(OUTPUT_DIR)" RELEASE_DIR="$(RELEASE_DIR)"

.PHONY: check-package-destination
check-package-destination:
	@test ! -e "$(ARTIFACT)" || { echo 'Artifact already exists; choose a fresh RELEASE_DIR to preserve it.'; exit 1; }

local-output:
	@$(MAKE) ucc-build OUTPUT_DIR=output VERSION="$(VERSION)"

ucc-build: dev-env check-runtime-pins check-modinput-scripts backport-deps $(UCC_GEN)
	@test -f "$$(dirname "$(BACKPORT_INSTALLER_PYTHON)")/../pyvenv.cfg" || { echo 'Installer must be the disposable build environment.'; exit 1; }
	PIP_NO_INDEX=1 PIP_FIND_LINKS="$(BACKPORT_ABS)/tool-wheels $(BACKPORT_ABS)/wheelhouse" \
		"$(UCC_GEN)" build --source "$(BACKPORT_DIR)/overlay/package" \
		--config "$(BACKPORT_DIR)/overlay/globalConfig.json" --ta-version "$(VERSION)" --output "$(OUTPUT_DIR)" \
		--python-binary-name "$(abspath $(BACKPORT_INSTALLER_PYTHON))" --pip-version 26.2.2 \
		--pip-custom-flag="--no-compile --ignore-installed --no-index --find-links=$(BACKPORT_ABS)/wheelhouse --require-hashes --python-version=3.9 --only-binary=:all:" \
		--overwrite

$(UCC_GEN): | dev-env
	@mkdir -p "$(BUILD_DIR)"
	$(UV) venv --python "$(UCC_PYTHON)" "$(UCC_VENV)"
	$(UV) pip install --python "$(UCC_VENV)/bin/python" "splunk-add-on-ucc-framework==$(UCC_VERSION)"

check-tools: dev-env
	@command -v grep >/dev/null
	@command -v "$(UV)" >/dev/null
	@"$(DEV_PYTHON)" --version
	@test -x "$(SLIM)"

check-runtime-pins: dev-env
	"$(BACKPORT_PYTHON)" scripts/build_backports.py --check

check-modinput-scripts:
	@for script in $(MODINPUT_SCRIPT_PATHS); do \
		test -x "$$script" || { echo "ERROR: $$script must be executable for Splunk modular input registration"; exit 1; }; \
	done

verify-package: verify-archive
	@$(MAKE) smoke-package BACKPORT_DIR="$(BACKPORT_DIR)"

verify-archive:
	@test -f "$(ARTIFACT)"
	@mkdir -p "$(BUILD_DIR)"
	@if tar -tzf "$(ARTIFACT)" | grep -Ei '$(FORBIDDEN_ARTIFACT_PATHS)'; then \
		echo 'ERROR: forbidden dependency or sensitive/local path found in artifact'; \
		exit 1; \
	fi
	"$(BACKPORT_PYTHON)" scripts/verify_backport_archive.py "$(BACKPORT_DIR)" --archive "$(ARTIFACT)" --generated "$(BUILT_APP)"

smoke-package:
	@app_path="$$("$(BACKPORT_PYTHON)" -c 'import json; print(json.load(open("$(BACKPORT_DIR)/artifact-verification.json"))["app"])')"; \
		"$(ADDON_PYTHON)" scripts/validate_backport_runtime.py "$$app_path" --smoke

test: dev-env
	"$(DEV_PYTHON)" -m unittest tests.test_dynatrace_entity_selectors -v

TEST_APP ?= $(BUILT_APP)
test-offline: dev-env
	@test -d "$(TEST_APP)/lib/splunktaucclib" || { echo 'Set TEST_APP to a built or extracted add-on directory.'; exit 1; }
	DYNATRACE_TEST_LIVE=0 DYNATRACE_TEST_APP="$(abspath $(TEST_APP))" \
		PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$(abspath $(TEST_APP))/lib:package/bin:." \
		"$(DEV_PYTHON)" -m pytest -q tests $(PYTEST_ARGS)

# Local-only HTTP/TLS fixtures bind 127.0.0.1; no tenant credentials are used.
SCALING_LIB ?= $(BUILT_APP)/lib
test-scaling:
	PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$(SCALING_LIB):package/bin:." "$(ADDON_PYTHON)" -m unittest \
		tests.test_dynatrace_entity_selectors tests.test_dynatrace_entity_telemetry \
		tests.test_dynatrace_entity_profile tests.test_entity_details_measured_replay \
		tests.test_entity_details_scaling tests.test_entity_details_integration \
		tests.test_entity_details_transport tests.test_entity_details_customer_beta \
		tests.test_entity_details_run_health tests.test_entity_details_production_logging -v

clean-build:
	rm -rf "$(BUILD_DIR)"

# One resolver/build path for both production candidates and review artifacts.
# The builder refuses an existing directory, including one with incomplete work.
backport-deps: dev-env
	@mkdir -p "$(BUILD_DIR)"
	UV="$(UV)" "$(BACKPORT_PYTHON)" scripts/build_backports.py --output "$(BACKPORT_DIR)"

backport-review:
	@$(MAKE) package BACKPORT_DIR="$(BACKPORT_DIR)" RELEASE_DIR="$(BACKPORT_DIR)/release-HOLD"
