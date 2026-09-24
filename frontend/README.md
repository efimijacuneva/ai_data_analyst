# Frontend

React + TypeScript + Vite single-page app, built in a multi-stage Docker image (Node build
stage, nginx serving stage), so no local Node.js install is required. See ADR-014 in
[../docs/decisions.md](../docs/decisions.md).

**Implemented in Phase 10.** Screens: login/register, dashboard, dataset upload and list,
dataset profile, question input, analysis progress and result (charts, ML metrics), history.
