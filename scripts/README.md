# scripts

Developer scripts. Each one is added in the phase that needs it:

- `generate_sample_data.py`: deterministic (seeded, stdlib-only) generator for `sample_data/*.csv`. Run: `python scripts/generate_sample_data.py`
- `smoke_test.py`: end-to-end Scenarios A/B/C against a running stack (Phases 9 and 15)
- `dev.ps1`: Windows helper mirroring the Makefile targets, since `make` isn't available by default on Windows (Phase 1)
