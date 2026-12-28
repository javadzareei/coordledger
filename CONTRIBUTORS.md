# Contributors

Thank you to everyone who has helped build coordledger.

This list comes from the repository's public history and is refreshed before each release.
Code is only one way to contribute: bug reports, reviews, tests, documentation and helpful
discussion all count. [GOVERNANCE.md](GOVERNANCE.md#recognition) explains how contributions are
recognized. People appear in the order of their first contribution. If you would like to be left out
or listed differently, open an issue or say so in a pull request.

Maintainer: [@javadzareei](https://github.com/javadzareei)

## Pull requests

- [@LetMeSleep8h](https://github.com/LetMeSleep8h)
  - [#18](https://github.com/javadzareei/coordledger/pull/18) Reject blank conflict text in hand-written acknowledgements
  - [#19](https://github.com/javadzareei/coordledger/pull/19) Trim operation prefixes after truncating the owner
  - [#24](https://github.com/javadzareei/coordledger/pull/24) Release unused per-ledger locks after writers finish
  - [#20](https://github.com/javadzareei/coordledger/pull/20) Validate the calendar date in operation IDs
- [@victorhobdev](https://github.com/victorhobdev)
  - [#21](https://github.com/javadzareei/coordledger/pull/21) Report invalid acknowledgment files in pending
  - [#33](https://github.com/javadzareei/coordledger/pull/33) Reject duplicate gate check names
- [@6Riemann9](https://github.com/6Riemann9)
  - [#42](https://github.com/javadzareei/coordledger/pull/42) test: cover error cases and ignore rules in gate.load\_acks
  - [#43](https://github.com/javadzareei/coordledger/pull/43) test: cover refusal and not-found paths in gate.load\_operation
- [@mdabydeen](https://github.com/mdabydeen)
  - [#47](https://github.com/javadzareei/coordledger/pull/47) fix(ops): respect umask when creating ledger files
- [@kukirin-ui](https://github.com/kukirin-ui)
  - [#50](https://github.com/javadzareei/coordledger/pull/50) ci: move GitHub Actions off deprecated Node.js 20
- [@humammoin09-blip](https://github.com/humammoin09-blip)
  - [#72](https://github.com/javadzareei/coordledger/pull/72) test: add ConfigError message checks for coordledger.toml (\#71)
  - [#73](https://github.com/javadzareei/coordledger/pull/73) docs: add pre-release ledger CI workflow template (\#3)
- [@BlackYuriJDU](https://github.com/BlackYuriJDU)
  - [#81](https://github.com/javadzareei/coordledger/pull/81) Say when coordledger uses the network and which git calls it runs

## Issues and reviews

- [@mdabydeen](https://github.com/mdabydeen)
  - reported [#70](https://github.com/javadzareei/coordledger/issues/70) parse\_timestamp accepts UTC offsets with minutes of 60 or more
