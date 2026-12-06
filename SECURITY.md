# Security policy

## Supported versions

| Version | Supported |
|---|---|
| 0.1.x | Yes |

## Reporting a vulnerability

Do not open a public issue for a security problem.

Report it privately through GitHub Security Advisories:
<https://github.com/chyong/mainspring/security/advisories/new>

Include:

- the affected version or commit;
- a minimal reproduction (code, configuration, or fixture);
- the impact you believe it has;
- any suggested fix, if you have one.

What happens next: we acknowledge the report within a few days, confirm the issue, prepare a fix,
and publish an advisory. You are credited unless you prefer otherwise.

## Scope

In scope:

- sandbox escape or policy bypass in `mainspring-sandbox`;
- path traversal or arbitrary file write in the coding tools or the upload endpoint;
- secret leakage into events, traces, logs, or error messages;
- authentication bypass in `mainspring-server`;
- SSRF in the web tools;
- prompt-injection paths that defeat guardrails.

Out of scope:

- vulnerabilities that require a compromised host or an already-leaked API key;
- denial of service caused by deliberately huge model responses when no budget is configured;
- issues in third-party providers or models.

## Handling secrets

API keys enter only through environment variables. Never paste a real key into an issue, a fixture,
or a test. If you find a committed secret, report it privately and rotate the key immediately.
