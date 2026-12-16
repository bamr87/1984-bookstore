# Releasing

> How a release of 1984 Bookstore is cut and published: release-please's release PR, the tag, and the container image on GHCR.

This repo calls the fleet's one release workflow, [bamr87/bamr87's reusable `release-please.yml`](https://github.com/bamr87/bamr87/blob/main/.github/workflows/release-please.yml) at `@v2` (decision D3, UPS-REPO-21). You don't bump versions or edit the changelog by hand: [release-please](https://github.com/googleapis/release-please) does.

## How a release happens

1. Land changes via PRs with **[Conventional Commit](https://www.conventionalcommits.org/)** titles (`fix:` → patch, `feat:` → minor, `feat!:`/`BREAKING CHANGE:` → minor while the version is below 1.0, major after).
2. On merge to `main`, **release-please opens or updates a "release PR"** that bumps the version and rewrites `CHANGELOG.md`.
3. **Merge the release PR** when you're ready to ship. That tags `vX.Y.Z`, creates the GitHub Release, and the `publish` job (bamr87/.github's `publish.yml`, chained in the same run) builds the container image for amd64 and arm64 and pushes it to `ghcr.io/bash-365/1984-bookstore` (no PyPI package).
4. Deploy the image with the **Deploy** workflow ([docs/operations.md](docs/operations.md)).

## What's tracked

- Version source: `pyproject.toml` (`version`) and `src/bookstore/__init__.py` (`__version__`, the line marked `x-release-please-version`).
- Manifest: `.release-please-manifest.json` · Config: `release-please-config.json`.

## Required setup

- GHCR: the run's own `GITHUB_TOKEN` with `packages: write` (granted in `release.yml`); the package's visibility is set once in the organization's package settings.
- A credential that may open the release PR. The repo is owned by `bash-365` and the workflow by `bamr87`, so `release.yml` passes it **by name**: GitHub hands `secrets: inherit` only to a reusable workflow of the caller's own owner. Today the hub's `@v2` takes one, `RELEASE_PLEASE_TOKEN` (a token with contents and pull-requests write on this repo). Without it, the release PR opens only if Settings > Actions > General > Workflow permissions has "Allow GitHub Actions to create and approve pull requests" on, and then the release PR's CI does not start by itself (a PR opened by `GITHUB_TOKEN` triggers no workflows); the run warns rather than fails when it cannot open the PR ([bamr87/bamr87#406](https://github.com/bamr87/bamr87/issues/406)).
- The fleet's release app replaces that token once the hub tags its support ([bamr87/bamr87#942](https://github.com/bamr87/bamr87/pull/942)) and moves `v2`: install the app on this repo, put `RELEASE_APP_CLIENT_ID` and `RELEASE_APP_PRIVATE_KEY` in its secrets (the hub's `tools/dash secrets push`), and add both to the `secrets:` block in `release.yml` ([docs/RELEASES.md](https://github.com/bamr87/bamr87/blob/main/docs/RELEASES.md#the-release-app)).

To cut a release manually (rare), merge any pending release PR, or push an empty `chore: release` commit to re-trigger release-please.
