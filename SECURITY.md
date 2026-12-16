# Reporting security concerns

Please keep suspected vulnerabilities, exposed secrets and private incident data out of public issues, pull requests and discussions.

1. If available, use **Security → Report a vulnerability** on the [repository security page](https://github.com/miladKatebzadeh/backend/security).
2. Otherwise, use a private contact method listed by the [maintainer](https://github.com/miladKatebzadeh). If none is available, request a private reporting channel without disclosing the issue.
3. Privately include the affected commit, deployment mode, potential impact and a minimal reproduction with synthetic data. Omit credentials, database dumps and private logs.

If a real credential was exposed, revoke or rotate it through its provider immediately. Removing a file from Git does not invalidate the credential.

## Deployment status

OpsHub is under development. Use isolated environments with fake data for evaluation. Review the [credential migration guide](docs/SECURITY_UPGRADE.md) and [release checklist](docs/HARDENING_RELEASE_GATE.md) before planning any deployment.
