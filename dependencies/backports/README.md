# App-maintained Python 3.9 dependency backports

These are app-maintained compatibility packages, not upstream releases or
Canonical-supported Splunk packages. David Connett owns this add-on and its
dependency maintenance. Ordinary `make package` builds this exact dependency set;
there is no separate ownership-approval requirement. Building a candidate does
not itself certify security, platform compatibility or Splunkbase acceptance.

## What is modified

- `requests==2.32.5+dynatrace.1`: Canonical CVE-2026-25645 patch, a transparent
  local version, and an exact dependency on our patched urllib3. Its runtime
  compatibility check parses the public portion before `+`; existing bounds
  remain enforced. Upstream's simple numeric parser rejects local suffixes.
- `urllib3==2.6.3+dynatrace.1`: six Canonical security patches covering
  CVE-2026-44431, CVE-2026-44432, CVE-2026-97687, CVE-2026-97688 and
  CVE-2026-97689; a static local version replaces build-time VCS version discovery.
  Earlier fixes are already present in upstream 2.6.3.
- `splunktaucclib==7.0.0+dynatrace.1`: reviewed packaging changes only. The urllib3
  bound becomes `==2.6.3+dynatrace.1`, Python is `>=3.9,<3.14`, and the isolated
  build uses poetry-core. No framework runtime logic is changed.

## Upstream SDK

The pinned PyPI source distribution for `splunk-sdk==2.1.1` has no published
wheel. The build retains the SDK's upstream Python files and version. It includes
the omitted Apache 2.0 license from the exact release commit when building the
local wheel. The requirements hash identifies that wheel. The manifest separately
pins the original PyPI archive and license. The other ten runtime packages
use published portable wheels. Build tools stay outside the app.

`manifest.json` pins source archives, patch members, exact packaging edits, and
upstream wheel hashes. `package/lib/requirements.txt` pins all fourteen final wheel
hashes, including three patched wheels and the locally built SDK. The builder
checks both before staging
the app and rejects a changed rebuilt wheel. It retains
the source/patch archives, applied patch files, distro copyright text, original
licenses and logs. Modified versions must never be represented as unmodified
upstream artifacts. Local version labels are not vulnerability suppressions.

## Build and verify

Use a fresh `.build` directory each time. Build tooling needs Python 3.12+ for
safe archive extraction; that does not change the add-on's Python 3.9 runtime.
The builder creates a disposable modern-Python toolchain for UCC's installer,
never the system or installed Splunk interpreter: UCC upgrades its pip. Current
patched pip requires Python >=3.10, so installation explicitly targets Python 3.9
using `--python-version=3.9 --only-binary=:all:`. All wheels are pure Python, and
the finished dependency graph is independently checked on actual Python 3.9.

```sh
make package VERSION=2.1.10 BACKPORT_PYTHON=python3.12 \
  BACKPORT_DIR=.build/release-2.1.10-r1 RELEASE_DIR=releases/2.1.10-rc1
```

The build downloads only the pinned public artifacts, verifies SHA-256 before
use, rejects unsafe archives and native wheels, applies security patches without
fuzz/offsets, and generates four wheels. Runtime resolution uses modern pip,
`--require-hashes`, `--no-index` and the local wheelhouse. No `--no-deps`, legacy
resolver, global pip update, app installation, upload or credential access.

Output includes `review-manifest.json` (the retained tooling filename),
`runtime-requirements.txt`, the complete wheelhouse, `sbom.cdx.json`, source/patch
evidence, a tracked-files-only package overlay, generated app and candidate
archive. `make package` verifies exact generated/archive file sets, wheel bytes,
provenance, executable modes, runtime dependencies, six input schemas and nine
REST-handler imports. Use a fresh build directory and release destination; older
artifacts are never overwritten. `make backport-review` invokes the same recipe
with a separate `release-HOLD` destination. Neither target installs or publishes.

Run the focused transport/collector and backport tests against extracted runtime
files. Verify all six input schemas and nine REST-handler imports, then perform
full handler/platform acceptance separately. Compare repeated wheel hashes.
Audit both the actual inventory and the public upstream base versions: scanners
may skip local versions they cannot find on PyPI. Keep raw reports and explicit
per-advisory dispositions; an unknown advisory or skipped dependency is not PASS.

```sh
# APP is the extracted review archive, not the installed Splunk app.
splunk cmd python3.9 scripts/validate_backport_runtime.py /path/to/APP
splunk cmd python3.9 scripts/validate_backport_runtime.py /path/to/APP --smoke
python3.12 -m unittest tests.test_dependency_backports
python3.12 scripts/audit_backport_inventory.py .build/backport-review-r1 \
  --pip-audit /path/to/pip-audit
```

See [SECURITY-REVIEW.md](SECURITY-REVIEW.md) for the per-advisory evidence map and
validation boundaries. The audit helper's exit success means report collection,
not security approval. It preserves skipped local versions and duplicate advisory
aliases in raw output; distinct CVEs should be counted by their alias IDs.

## Maintenance and production gates

The Dynatrace add-on maintainer owns this repackaging; it does not acquire a
Canonical or upstream support SLA. Before each release, check Requests, urllib3, UCC,
Canonical notices and the full locked inventory for new advisories. Review any
new fix, update the local revision and patch hashes, repeat security/compatibility
tests, and generate new artifacts. Never overwrite an earlier local revision.

Rollback means retaining or returning to a separately approved app/configuration;
do not downgrade to a known vulnerable release just to satisfy a version bound.
Remove this fork once upstream has a supported, fully patched compatible set.

Retain the source-signature evidence, licenses, patch-level regression results,
fresh advisory dispositions, exact-package tests and supported-platform matrix
with each candidate. Local Splunk 10.0.11/Python 3.9 and 10.2.8/Python 3.9/3.13
qualification is recorded in the dated release reports. Splunk 9.x is not claimed:
the tested 9.4 runtime's OpenSSL is too old for urllib3 2.x. Python 3.9 test success
alone does not establish all-platform support or resolve platform vulnerabilities.
Remote vetting and release-specific payload/capacity evidence remain distinct from
build reproducibility; see the current release report for their actual status.

Sources: [Requests notice](https://ubuntu.com/security/notices/USN-8825-1),
[urllib3 notice](https://ubuntu.com/security/notices/USN-8926-1),
[UCC upstream metadata](https://pypi.org/pypi/splunktaucclib/7.0.0/json).
