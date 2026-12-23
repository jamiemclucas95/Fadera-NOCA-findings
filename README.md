# Fadera / NOCA

Engineering notes and source references from integrating NOCA into a music production application.

| Area | Source | NOCA issue |
| --- | --- | --- |
| Windows enumeration and capture | [visual backend](phase10/visual_backend.py), [minimal example](windows.py) | [#101](https://github.com/NVIDIA/NOCA/issues/101) |
| Action recovery | [execution loop](phase10/execution_loop.py), [fallback strategy](phase10/fallback_strategy.py) | [#120](https://github.com/NVIDIA/NOCA/issues/120), [#87](https://github.com/NVIDIA/NOCA/issues/87) |
| Scoped observation | [visual reader](phase10/visual_read.py) | [#97](https://github.com/NVIDIA/NOCA/issues/97), [#134](https://github.com/NVIDIA/NOCA/issues/134) |
| Streaming and turn isolation | [Gemini adapter](phase10/gateway/gemini_live.py) | [#134](https://github.com/NVIDIA/NOCA/issues/134) |
| Display scaling | [HiDPI geometry](phase10/hidpi_coords.py) | [#134](https://github.com/NVIDIA/NOCA/issues/134) |

The [source notes](phase10/README.md) describe dependencies and limitations. These are reference implementations, not upstream patches. Windows runtime validation and comparative benchmarks are pending. The small recovery example can be checked with `python -m unittest -v`.

## License

[Apache 2.0](LICENSE).
