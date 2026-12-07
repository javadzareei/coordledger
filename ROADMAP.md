# coordledger roadmap

## Good first issues

### Add schema-to-validator conformance fixtures

Run shared synthetic records through a JSON Schema checker and the Python validator in CI.
Document where the Python validator applies additional checks and keep runtime dependency-free.

### Provide a pre-release ledger CI template

Test a copyable workflow that installs a trusted wheel or an immutable source revision.
Keep the existing PyPI template for published releases.

### Document and test the platform guarantees

Exercise package installation, timezones, and file writes across supported operating systems.
Document where local coordination is supported and how unsupported operations report errors.

## Planned improvements

- Verify Git commit signatures for authorizations against an explicit allow-list.
- Detect overlapping windows across active shared operations.
- Make participant status and required approvals easier to inspect.
- Generate example path ownership rules from ledger configuration.
