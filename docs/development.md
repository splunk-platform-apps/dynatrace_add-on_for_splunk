# Development and testing

[UCC](https://splunk.github.io/addonfactory-ucc-generator/) generates the UI
and handlers from [globalConfig.json](../globalConfig.json) and
[package/](../package/). Edit source files, not generated output.
[Build scripts](../scripts/) prepare and verify the
[patched dependencies](../dependencies/backports/README.md).
[Synthetic benchmarks](../tests/benchmarks/) are test-only.

## Build a local candidate

Use Bash, Git, Make, ripgrep and uv. From the repository root:

```sh
make dev-env
uv pip install --python .venv/bin/python -r requirements-dev.txt
make test
make candidate BACKPORT_DIR=.build/local-1 RELEASE_DIR=releases/local-1
make test-offline BACKPORT_DIR=.build/local-1
```

The first test checks entity selectors without a build. The offline suite uses
the generated app and loopback fixtures, not tenant credentials. Historical
replays need the v2.1.6 and v2.1.8 Git tags. To test an extracted package instead,
run `make test-offline TEST_APP=/path/to/Splunk_TA_Dynatrace`.

Use new build and release directories for each candidate. The build needs network
access for pinned sources and tools. The Makefile builds patched wheels, checks
all fourteen hashes, runs UCC in a separate environment, installs runtime wheels
offline, packages with SLIM and compares the archive with the build output.
A plain `ucc-gen build` cannot resolve the app-specific versions from PyPI.
Do not install dependencies globally or directly into Splunk.

## Verify with Splunk

A candidate is not a qualified release. To verify the same archive and import
the input schemas and REST handlers, use Splunk's interpreter and environment.
For example, on a Mac with Splunk installed:

```sh
SPLUNK_HOME=/Applications/Splunk SPLUNK_ETC=/Applications/Splunk/etc \
SPLUNK_DB=/Applications/Splunk/var/lib/splunk \
make verify-package BACKPORT_DIR=.build/local-1 RELEASE_DIR=releases/local-1 \
  ADDON_PYTHON=/Applications/Splunk/bin/python3.9
```

Use `make package` with a fresh directory pair and the same runtime settings to
build and smoke-test in one step. Do not wrap the build in `splunk cmd`: it
changes the CA environment used for public downloads. To rebuild a symlinked
development app in `output/`, use `make local-output BACKPORT_DIR=.build/local-2`
only when you intend to replace that output.

See [release qualification](release-2.1.9.md) for exact-archive tests and
platform limits. Preserve the qualified archive; rebuilding the same version
does not reproduce its qualification.
