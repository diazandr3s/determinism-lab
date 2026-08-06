# Security policy

## Supported use

The dashboard is a single-user loopback application. It is not reviewed as a LAN, shared, hosted,
or Internet-facing service. Do not bind it to a non-loopback address, expose it through a tunnel or
reverse proxy, or relax its session-token/Origin checks without a separate threat review.

Targets are reached with the system OpenSSH client in BatchMode. Keep private keys in the user's
SSH agent/configuration; never put credentials, tokens, addresses, aliases, or ProxyCommand secrets
in this repository or result bundles.

## Reporting

Report suspected vulnerabilities privately through the organization's approved internal security
channel and notify the authenticated repository maintainer group. Do not open a public issue or
attach secrets, registry files, unrestricted logs, or unredacted result data.

Include affected commit/version, reproduction with sensitive values removed, impact, and whether a
target was mutated. Maintainers coordinate fixes and release notes through the internal process.

## Operational safeguards

- Keep the dashboard session token private and restart the server if it may have leaked.
- Review every `labctl` dry-run; approval flags are intentionally separate.
- Treat `--approve-sudo`, network-interface changes, image replacement, firmware, driver, and OS
  changes as device-owner operations.
- Verify deployment and result SHA-256 manifests before use.
- Never execute benchmark configuration as shell text; requests must pass typed validation.

