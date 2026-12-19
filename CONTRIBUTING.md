# Contributing to Lead-Brain

Submit contributions under [AGPL-3.0-only](LICENSE) only when you have authority to do so. Identify third-party material and preserve its licenses and required notices. See [distribution terms](docs/LICENSING.md).

Include the expected behavior, actual behavior and reproduction steps with synthetic data. Report security problems privately.

## Check your change

For the Python tests use an isolated environment, install the dependencies for the code you changed and run focused unittest modules from the project root. For example, with the self-hosted Python dependencies installed, run

```bash
python -m unittest tests.test_release_duplicates tests.test_release_refresh
```

For frontend changes use Node 22 and run `npm ci`, `npm run test:unit` and `npm run typecheck` in `web/`. Test the distribution with `./leadbrain install light` in a disposable copy using a distinct project name and port. Keep fixture overrides out of normal startup.

Database integration tests can drop tables and flush queues. Only use fresh disposable services. PostgreSQL tests require `TEST_DATABASE_URL` targeting `leadbrain_test` or `leadbrain_phase11_test`. The real process tests additionally require the latter database and isolated Valkey database 15 on loopback port 16379. Never point them at an installation containing real data.

Add a regression case for a fix. Keep the crawler networkless, preserve workspace scoping and prove migrations on populated databases. Use local fixtures, keep AI optional and describe exactly which checks passed or were skipped. Review changed files for credentials, customer data, screenshots, logs, backups, cached models and generated files before sending a patch.
