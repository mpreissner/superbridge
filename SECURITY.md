# Security policy

## Reporting a vulnerability

Please report security issues privately through GitHub's
[private vulnerability reporting](https://github.com/mpreissner/superbridge/security/advisories/new),
not in a public issue. Include what you found, how to reproduce it, and the
SuperBridge version (the `VERSION` file, or the add-on version).

## Supported versions

Fixes go into the latest release only.

## Scope

SuperBridge talks to your UniFi Protect console and Home Assistant on your
own network. In scope: anything that lets someone on that network, or a web
page in your browser, read secrets (the HA token, console SSH login, pairing
keys) or control SuperBridge without access to the admin UI.
