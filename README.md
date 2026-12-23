# Fadera / NOCA contribution candidates

Standalone reference examples adapted from inspected Fadera Phase 10 architecture, not upstream patches.

- [#101](https://github.com/NVIDIA/NOCA/issues/101): `windows.py` demonstrates native HWND discovery without desktop UIA sibling walking. It does not preserve UIA root parity, implement cloaking checks, or provide an application allowlist. Validate these before integration. Windows execution has not been tested here.
- [#120](https://github.com/NVIDIA/NOCA/issues/120) and [#87](https://github.com/NVIDIA/NOCA/issues/87): `recovery.py` distinguishes verified results, confirmed pre-write rejection, stale pre-write observations and uncertain writes. Never infer pre-write rejection from HTTP status alone; require a controller contract. The example does not implement actual retries, state reconciliation or approval handling.
- [#97](https://github.com/NVIDIA/NOCA/issues/97): future observation-only MCP adapter; not included.
- [#134](https://github.com/NVIDIA/NOCA/issues/134): future streaming adapter contribution; not included. Relevant design: authenticated sessions, explicit turn boundaries, cancellation, credential-safe logging, and no speculative output admitted as commands. These do not solve pre-encoder redaction.

## Tests
Run `python -m unittest -v`. The four tests cover only the reference recovery mapping.

## Benchmark proposal
On Windows, compare native enumeration and existing UIA enumeration on the same desktop, recording cold/warm p50/p95, root-set parity and failures. No benchmark claims are made by this package.

## Publication
No license has been selected. No private credentials or raw Fadera source are included.
