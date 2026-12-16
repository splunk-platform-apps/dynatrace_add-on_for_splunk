## Setup of developer env

For the 2.1.9 installable artifact, compatibility, verification and upgrade
instructions, see [release qualification](docs/release-2.1.9.md). The GitHub
release uses the already qualified archive, not an automatic CI rebuild.

Note: Must install docker desktop, vscode or pycharm pro optional

AppInspect requires libmagic. Packaging requires Python 3.12+, SLIM and a
Python 3.9 or 3.13 runtime for validation; UCC is installed in a private build
environment. The old Python 3.7 development/test dependency set is not the
production packaging path.

```bash
git clone git@github.com:splunk/<repo slug>.git
cd <repo dir>
git submodule update --init --recursive

# Build and verification commands are below. Do not install app runtime
# dependencies into your global Python or Splunk installation.

uv venv .venv --python 3.12
source .venv/bin/activate
uv pip install -r requirements-dev.txt
```


## Package build

Use the Makefile instead of invoking `ucc-gen` directly. It builds the app-maintained
security backports from pinned sources, verifies all fourteen wheel hashes, and
installs the dependencies offline for the Python 3.9 target. Build tooling requires
Python 3.12+; `ADDON_PYTHON` selects the actual interpreter used for package checks.
See [dependency maintenance and provenance](dependencies/backports/README.md).

```bash
make package VERSION=2.1.9 \
  BACKPORT_DIR=.build/release-2.1.9-r1 RELEASE_DIR=releases/2.1.9-rc1
```

The build directory and archive must be new; previous candidates are preserved.
The tarball is checked against generated files and the exact wheel inventory,
followed by no-network input-schema/REST-handler import checks. Building does not
install, publish, or replace qualification of the actual artifact on supported
Splunk versions. Do not resolve the custom versions from PyPI or use a legacy
resolver to bypass their dependency constraints.

When validating with Splunk's bundled interpreter, supply its runtime paths.
Do not wrap the entire build in `splunk cmd`: it also changes the CA environment
used by the separate build-tool Python when downloading public dependencies.
For the standard macOS installation:

```bash
SPLUNK_HOME=/Applications/Splunk SPLUNK_ETC=/Applications/Splunk/etc \
SPLUNK_DB=/Applications/Splunk/var/lib/splunk \
make package VERSION=2.1.9 \
  BACKPORT_DIR=.build/release-2.1.9-r1 RELEASE_DIR=releases/2.1.9-rc1 \
  ADDON_PYTHON=/Applications/Splunk/bin/python3.9
```

When an installation change is intended, the local Splunk symlinked app can be
rebuilt at `output/Splunk_TA_Dynatrace` with:

```bash
make local-output VERSION=2.1.9 BACKPORT_DIR=.build/local-2.1.9-r1
```


## Test

Using docker

```bash
pytest
```

Using external Splunk instance with Eventgen and app pre-installed

```bash
pytest --splunk-type=external --splunk-host=something --splunk-user=foo --splunk-password=something
```
