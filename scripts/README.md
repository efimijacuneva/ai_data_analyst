# scripts

Developer scripts. Each one is added in the phase that needs it:

- `generate_sample_data.py`: deterministic (seeded) generator for `sample_data/*.csv` (Phase 3)
- `smoke_test.py`: end-to-end Scenarios A/B/C against a running stack (Phases 9 and 15)
- `dev.ps1`: Windows helper mirroring the Makefile targets, since `make` isn't available by default on Windows (Phase 1)
