# Releasing

This repo uses the standardized [bamr87 release pipeline](https://github.com/bamr87/.github#readme). You don't bump versions or edit the changelog by hand: [release-please](https://github.com/googleapis/release-please) does.

## How a release happens

1. Land changes via PRs with **[Conventional Commit](https://www.conventionalcommits.org/)** titles (`fix:` → patch, `feat:` → minor, `feat!:`/`BREAKING CHANGE:` → minor while the version is below 1.0, major after).
2. On merge to `main`, **release-please opens or updates a "release PR"** that bumps the version and rewrites `CHANGELOG.md`.
3. **Merge the release PR** when you're ready to ship. That tags `vX.Y.Z`, creates the GitHub Release, and `publish.yml` builds the container image for amd64 and arm64 and pushes it to `ghcr.io/bash-365/1984-bookstore` (no PyPI package).
4. Deploy the image with the **Deploy** workflow ([docs/operations.md](docs/operations.md)).

## What's tracked

- Version source: `pyproject.toml` (`version`) and `src/bookstore/__init__.py` (`__version__`, the line marked `x-release-please-version`).
- Manifest: `.release-please-manifest.json` · Config: `release-please-config.json`.

## Required setup

- GHCR: the workflow's `GITHUB_TOKEN` with `packages: write` (granted in `release.yml`); the package's visibility is set once in the organization's package settings.
- The fleet's release app, which opens the release PR so that it runs CI: the `RELEASE_APP_CLIENT_ID` and `RELEASE_APP_PRIVATE_KEY` secrets and the app installed on this repo. The hub fans both out (`tools/dash secrets push` in bamr87/bamr87). Without them, the release PR opens only if Settings > Actions > General > Workflow permissions has "Allow GitHub Actions to create and approve pull requests" on.

To cut a release manually (rare), merge any pending release PR, or push an empty `chore: release` commit to re-trigger release-please.
