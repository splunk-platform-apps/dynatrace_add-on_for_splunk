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
- `splunktaucclib==8.2.0+dynatrace.1`: reviewed packaging changes only. The urllib3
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

The three patched wheels and the `splunk-sdk` wheel are committed in
`dependencies/wheels/`. `package/lib/requirements.txt` points pip at that folder
(`--find-links ../../dependencies/wheels`) and pins every wheel by SHA-256, so a
plain `ucc-gen build` (the org CI, `make build`) installs them without any extra step.
UCC 6.6 and later require splunktaucclib 8.2.0 or newer for add-ons with a UI.

```sh
make check-backports   # offline: manifest, pins and committed wheels agree
make backports         # rebuild the four wheels from pinned sources and update the pins
```

`make backports` downloads only the pinned public archives and patches, verifies
their SHA-256, applies patches without fuzz or offsets, and builds the wheels with
`SOURCE_DATE_EPOCH` so rebuilds are byte-identical. It needs Python 3.12+
(`BACKPORT_PYTHON`) and `uv`. Evidence (logs, sources, SBOM, review manifest) goes
to a fresh `.build/backports-*` directory, which is not committed.

Validate a built app with Splunk's own interpreter on each supported runtime:

```sh
splunk cmd python3.9 scripts/validate_backport_runtime.py output/Splunk_TA_Dynatrace --smoke
splunk cmd python3.13 scripts/validate_backport_runtime.py output/Splunk_TA_Dynatrace --smoke
```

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
[UCC upstream metadata](https://pypi.org/pypi/splunktaucclib/8.2.0/json).
