# Phase 10 source references

These six files are copied from the Fadera Studio 0.4.58 Phase 10 source snapshot for engineering review. They are original implementation references, not drop-in NOCA patches.

| Source | Relevant issue | Purpose |
|---|---|---|
| visual_backend.py, visual_read.py | [#101](https://github.com/NVIDIA/NOCA/issues/101), [#97](https://github.com/NVIDIA/NOCA/issues/97), [#134](https://github.com/NVIDIA/NOCA/issues/134) | Win32 enumeration, application-scoped observation, bounded UIA reads and targeted capture |
| execution_loop.py, fallback_strategy.py | [#120](https://github.com/NVIDIA/NOCA/issues/120), [#87](https://github.com/NVIDIA/NOCA/issues/87) | Bounded recovery, stale-state handling and uncertain-write protection |
| gateway/gemini_live.py | [#134](https://github.com/NVIDIA/NOCA/issues/134) | Speech transcription boundaries, cancellation and authenticated upstream streaming |
| hidpi_coords.py | [#134](https://github.com/NVIDIA/NOCA/issues/134) | Coordinate normalization; geometry is not permission to click |

## Integration and validation limits
The visual modules are DAW-specific and depend on one another. The execution modules may optionally use other Fadera capabilities that are not included. The speech adapter requires Python 3.11+ and a compatible websockets package for real connections, plus an authenticated host application and provider credentials supplied at runtime. It is not a duplex execution agent or a sensitive-pixel redaction system. Window filtering and title scrubbing do not guarantee privacy of pixels inside an allowed window. The source snapshot is unsigned and not validated in live DAWs. No upstream tests or runtime benchmarks have been run for this publication. Matching regression files were not located in the available source tree. See the repository [Apache 2.0 license](../LICENSE).

The root-level examples remain separate simplified references.
