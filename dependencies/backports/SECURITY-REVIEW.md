# Security disposition: app-maintained backports

Updated 2026-10-23. This is an engineering evidence map, not a
scanner suppression file, vendor-support claim, or approved VEX exemption.
No finding is ignored in the raw audit. David Connett is the app maintainer;
the earlier requirement to identify another owner was an erroneous release gate.
Fresh candidate verification remains required; ownership does not replace tests.

The runtime inventory contains 14 distributions. Four local-version packages
cannot be looked up on PyPI. Their skipped results are not PASS. A second audit
uses the public upstream base versions for **all 14** packages, without dependency
resolution or installation. The actual runtime graph is independently resolved
offline with modern pip, pinned hashes and all transitive dependencies.

## Advisory evidence

The six findings on current upstream bases have seven pinned Canonical patches:

| Advisory | Included change | Focused regression evidence |
|---|---|---|
| Requests CVE-2026-25645 | `CVE-2026-25645.patch` | ZIP extraction returns distinct, private temporary files |
| urllib3 CVE-2026-44431 | `CVE-2026-44431.patch` | Cross-host redirect through proxy pool strips Authorization, Cookie and Proxy-Authorization without mutating caller headers |
| urllib3 CVE-2026-44432 | `CVE-2026-44432.patch` | Draining after a partial compressed read does not continue decoding |
| urllib3 CVE-2026-97687 | `CVE-2026-97687-1.patch`, `-2.patch` | Proxy TLS context retains verification independently of an insecure origin; origin client identity is not forwarded |
| urllib3 CVE-2026-97688 | `CVE-2026-97688.patch` | Deflate EOF with trailing bytes terminates rather than retaining an endless tail |
| urllib3 CVE-2026-97689 | `CVE-2026-97689.patch` | Overlong chunk-size and trailer lines are rejected |

Earlier held-release findings are covered in the selected upstream bases:

| Advisory | Upstream base coverage | Validation boundary |
|---|---|---|
| Requests CVE-2024-47081 | Fixed in 2.32.4, included in 2.32.5 | Destination-host `.netrc` regression test |
| urllib3 CVE-2025-50181 | Fixed in 2.5.0, included in 2.6.3 | Base identity and existing redirect/transport tests; not a full upstream CVE test suite |
| urllib3 CVE-2025-66418 | Fixed in 2.6.0, included in 2.6.3 | Excessive decoder-chain rejection |
| urllib3 CVE-2025-66471 | Fixed in 2.6.0, included in 2.6.3 | Bounded gzip reads; no Brotli extra is bundled |
| urllib3 CVE-2026-21441 | Fixed in 2.6.3 | Drain behavior and base identity; no Brotli extra is bundled |

The pinned fixes have focused regression evidence, including actual HTTP/HTTPS
proxy handshakes and deadline cancellation on the qualified runtimes. These tests
are not a complete upstream suite or proof of every TLS/proxy combination. Optional Brotli/Zstandard
dependencies are absent and must not be introduced without a separate audit.

## Additional app-owned changes

- Requests' compatibility parser strips the PEP 440 local suffix before its
  existing numeric bounds checks. Invalid/too-old public versions still fail.
- Requests and UCC require exactly the patched urllib3 local version.
- UCC's package Python range is `>=3.9,<3.14`; runtime framework logic is unchanged.
- Static version/build metadata makes urllib3 reproducible without VCS tooling.
- SDK 2.1.1 receives the omitted Apache license from its exact upstream release
  commit. Its only Python change is the transparent local-version declaration.

Exact old/new edits, source/patch/license hashes and URLs are in `manifest.json`.
All original wheel license files are retained and wheel RECORD hashes checked.
The retained Requests and urllib3 Debian source-control signatures were verified
against the published uploader fingerprint, including the exact patch-archive
hashes. The retained signature identities are in `source-signatures.json`;
the public qualification summary is in `docs/release-2.1.9.md` at repository root.
That authenticates the source provenance, not the correctness of every patch or a
vendor warranty for these derived packages. Preserve all license/NOTICE files
and transparent modification records when rebuilding or redistributing.

## Required review and update process

1. Maintain these packages as part of the add-on. Canonical maintains Ubuntu
   source packages, not this Splunk redistribution or UCC compatibility fork.
2. Review every patch and metadata/parser change against the retained pristine
   archives; review the license/NOTICE requirements and signature trust chain.
3. Check fresh upstream-base and actual-inventory audits. A new CVE, unresolved
   package, missing record or unmapped advisory blocks release. Do not remove
   findings or treat a local suffix as a security fix.
4. Run full HTTP/HTTPS proxy and REST lifecycle acceptance on the target older
   Splunk/Linux matrix. Embedded Python 3.9 in Splunk 10.2.2 is useful evidence,
   not proof that every older Splunk release is supported. Python 3.7/3.8 are not
   claimed; OpenSSL must satisfy urllib3 2.x requirements.
5. Complete the concrete release checks and Splunkbase vetting appropriate to
   the intended distribution; report untested environments and live capacity
   limits honestly. Keep default `legacy_serial` and diagnostics off.
6. On any subsequent approved library change, increment the local revision,
   refresh the manifest, repeat validation and keep the prior evidence immutable.

Primary sources: [Requests USN-8825-1](https://ubuntu.com/security/notices/USN-8825-1),
[urllib3 USN-8926-1](https://ubuntu.com/security/notices/USN-8926-1),
[SDK release 2.1.1](https://github.com/splunk/splunk-sdk-python/releases/tag/2.1.1),
[local version identifiers](https://packaging.python.org/en/latest/specifications/version-specifiers/#local-version-identifiers).
