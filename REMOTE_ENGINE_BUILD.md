# Third-party remote-engine component build

This directory contains the corresponding RustDesk OSS integration patch and
reproducible component build helpers. OmniLink application source remains private.
RustDesk is pinned to 95cca3f661f635b3cc85c04935fe8d96d8f432ef (AGPL-3.0).
Its hbb_common submodule is built with the accompanying source adapter.

The workflow builds the pinned upstream source with the official Flutter runner
ABI, verifies the runtime, and stores unsigned intermediates in a commit-bound
draft release. These are not application updates and are not selected by clients.
Developer signing stays outside the public runner. Existing public installers,
connection records, releases, and rollback packages are retained.

Apply scripts/patch_rustdesk_engine.py to the pinned recursive checkout and follow
.github/workflows/remote-engine-build.yml for compiler, bridge and codec versions.
The packaged ZIP contains the source diffs, adapter, upstream identity and license.
