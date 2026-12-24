# ops-money · LOOM

LOOM is a local, single-operator daily channel engine. One channel defines a promise, an approved brief or evidence bundle supplies the material, and one local command produces a complete, verified 18-second 1080 × 1920 episode package. An explicit eligibility gate decides ALLOW, HOLD or DENY before any expensive work. A stored plan can be inspected, verified and replayed without asking a model to rewrite the story.

The long-term direction (see `PLANS.md` and `docs/decisions.md`) adds unattended selection, operator revision control, additional formats and authorised delivery. This repository currently implements the **P0 local episode slice** only.

## Intended user and non-goals

- Intended user: one operator running a general-audience channel on a single machine, offline after provisioning.
- Current non-goals: model inference, narration/audio, publishing or social APIs, schedules, web UI, SaaS/multi-tenancy, databases or queues, GPU purchase, restricted-profile production, arbitrary generated code execution, cloud telemetry and training pipelines.
- A fixture-based test never counts as a real model run. No delivery step runs without separate explicit authorisation.

## Setup and use

Requirements: Python 3.11+, `ffmpeg` and `ffprobe` on `PATH`. Dependencies are pinned in `requirements.txt`.

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m loom run --brief briefs/form-field-2026-12-24.json --out out
.venv/bin/python -m loom verify --out out --channel form-field --date 2026-12-24
.venv/bin/python -m loom replay --out out --channel form-field --date 2026-12-24
.venv/bin/python -m loom inspect --out out --channel form-field --date 2026-12-24
```

`run` writes a public package to `out/packages/<channel>/<date>/` (video, four scene cards, cover, SRT, caption, credits) and a private manifest outside it at `out/state/private/<channel>/<date>.json`. A repeated run for an occupied slot verifies and reuses the existing package; a different plan for the same slot is held.

Exit codes: `0` success, `1` error, `3` HOLD (missing/expired/unknown input or policy evidence), `4` DENY (prohibited use or profile isolation fault).

## Verify

`./scripts/check` is the required entry point: ruff, bytecode compile and unittest (including end-to-end render, verify, replay, reuse, tampering and negative policy cases). It fails if `.venv` or FFmpeg is missing. CI in `.github/workflows/check.yml` installs the same prerequisites and invokes the same command.

Manual acceptance check: inspect `out/packages/form-field/2026-12-24/episode.mp4` with `ffprobe`; it must be 1080 × 1920, 30 fps, H.264 yuv420p, 18 s, with a passing `verify` and `replay`.

## Release and recovery

This is a local-only tool with no deployed service. Packages under `out/packages/` are immutable; the private manifest records the plan, evidence, policy decision, renderer versions and file digests. `replay` rebuilds from the saved plan and compares digests. To retract a local package, delete its package directory and private manifest; no remote post is undone by this (there is no delivery step yet). Release means bumping the pinned toolchain/dependencies, running `./scripts/check`, and validating a fresh `run`/`verify`/`replay`. Roll back by checking out the previous commit and reinstalling the pinned requirements.

## Rights

No license is granted yet; the owner must choose a license or rights statement before distribution. Discovery material in `.discovery/` is non-authoritative and must not be committed or published without explicit authorisation.

## Development

Read `AGENTS.md`, `PLANS.md` and `docs/decisions.md`. Discovery references are evidence, not task authority.
