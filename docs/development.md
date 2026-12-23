# Development

Use Python, Make and uv from the repository root. UCC generates the app UI and
handlers from [globalConfig.json](../globalConfig.json) and [package/](../package/).
Edit those sources rather than generated output.

## UCC build

The Makefile pins UCC to 6.4.0, the version used successfully with the 2.1.9
dependency set. `make build` creates the UCC build environment and generates the
app under `output/`. `make package` also writes a versioned archive under
`dist/`.

```sh
make build
make package
```

Each UCC version gets its own virtual environment under `.venv/`. To create or
use another version without replacing the 6.4.0 environment, pass the version
to Make:

```sh
make build UCC_VERSION=6.6.1
```

The version number is a build-tool pin; it does not change the app's runtime
dependencies. The app-specific dependency backports are documented in
[dependencies/backports](../dependencies/backports/README.md).

## Tests

Install the development requirements into the UCC environment and run the
project tests with that environment's Python:

```sh
uv pip install --python .venv/ucc-6-4-0/bin/python -r requirements-dev.txt
.venv/ucc-6-4-0/bin/python -m pytest -q tests
```

The tests use local fixtures; they do not qualify an archive against a live
Splunk deployment. Keep test and build output out of the source package.

## Documentation

`make docs-build` fetches the shared documentation tooling and builds the site
from `docs/` into `website/`. Review generated output locally; do not edit the
generated site directly.

## Release qualification

A successful local build or test run is not a release qualification. The
[2.1.9 qualification record](release-2.1.9.md) applies only to the 2.1.9
archive. Qualify and record each release archive separately before publication.
