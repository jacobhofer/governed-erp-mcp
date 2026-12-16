# Security

This is a demo, not a product, but I'd still like to hear about security problems in it.

Please report one privately: open the repo's Security tab and choose "Report a vulnerability". Please don't open a public issue for it.

Everything in the repo is made up, including the vendors and the bank numbers, so no real data is at risk. The most useful reports are ways around the guardrails: getting a bill approved or posted without a person, changing where a bill pays, getting a full bank number into a log, or editing the audit log without `apctl audit verify` noticing. [docs/threat-model.md](docs/threat-model.md) lists what's covered and what isn't.
