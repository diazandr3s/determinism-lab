# Ownership

Ownership is role-based so the repository can move between field teams without embedding personal
addresses.

| Area | Accountable role |
|---|---|
| Measurement semantics, effective manifest, qualification | Determinism Lab technical maintainer |
| Controller UI/API, `labctl`, agent skills | Determinism Lab software maintainer |
| Qualified platform profile and hardware release gate | Platform owner plus technical maintainer |
| Device drivers, firmware, OS image, cabling, network | Site/device owner |
| Security reports | Internal product security process plus repository maintainer |
| Third-party/license review and any external release | Legal/open-source review owner |

The authenticated repository's maintainer group is the approval authority for protected-branch
changes and releases. Each field deployment must record a local site/device owner outside the
repository; do not commit their contact details or machine addresses.

At least one measurement maintainer and one software maintainer review changes that can alter
numbers, wire/manifest schemas, clock qualification, benchmark aggregation, or result export.

