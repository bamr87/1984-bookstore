# Security policy

> How to report a vulnerability in 1984 Bookstore, and what is in scope.

## Reporting

Please report vulnerabilities privately through GitHub's [private vulnerability reporting](https://github.com/bamr87/1984-bookstore/security/advisories/new) for this repository. Do not open a public issue. You should get an acknowledgement within a week.

## Scope

1984 Bookstore is designed to run on a shop's own machine or private network. The web app and API have **no authentication** in 0.1: do not expose `bookstore serve` to the internet. Bind it to `127.0.0.1` (the default) or put it behind a reverse proxy that authenticates. Reports about the API, the import paths (CSV, JSON, image uploads), the web UI and the container are in scope.

## Supported versions

Only the latest release receives fixes.
