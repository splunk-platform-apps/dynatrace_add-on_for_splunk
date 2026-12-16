# Public synthetic test support

This directory contains the helper modules needed by the release regression suite.
Default account/configuration and workload values are invented examples, not
customer measurements. Internal lab records, customer-derived inventory counts,
investigation reports and custom customer source history are deliberately absent.

Historical contract/replay tests require public `v2.1.6` and `v2.1.8` Git tags.
Fetch those tags when testing a shallow clone. The tests use synthetic responses;
the loopback HTTP/TLS fixtures do not contact a real Dynatrace tenant.

Run the exact-archive suite with `scripts/validate_backport_runtime.py` as described
in [release qualification](../../docs/release-2.1.9.md). Profiling helpers are test
tools only and are not bundled in the installable app.
