# Security policy

## Reporting a vulnerability

Please **do not open a public issue** for security problems. Use GitHub's
private reporting instead: **Security → Report a vulnerability** on
https://github.com/AppunikCompany/micro-os/security/advisories/new

Include what you found, how to reproduce it, and the impact you expect. We aim
to acknowledge reports within 3 business days and to ship a fix or mitigation
as soon as we can verify it. We will credit you in the release notes unless you
prefer otherwise.

## Supported versions

MicroOS has no tagged releases yet. Fixes land on `main`; run the latest commit.

## Threat model: what to know before deploying

- **Tenant keys are powerful.** A tenant API key can create spawns and use the
  per-spawn Python REPL, which executes code on the host. Treat a tenant key as
  code-execution access, and only issue keys to parties you trust that far.
- **Operators vs tenants.** Cross-tenant views (`usage?all=true`, `/api/mesh`,
  `/api/cache/clear`) require an admin key. Keep admin keys off any client that
  tenants can reach.
- **Lending the browser to other apps.** If you expose the CDP gateway to
  third-party apps, run the lender in worker mode (`MICROOS_MODE=worker`) so it
  serves only health, the gateway and reads, with no spawn or REPL endpoints.
- **Egress.** The egress proxy and netguard block private, loopback and
  link-local destinations to limit SSRF. Webhook targets are validated at
  registration; DNS rebinding between validation and delivery is a known gap.
- **Secrets at rest.** Login vault entries and recorded flows are encrypted
  with Fernet when `MICROOS_VAULT_KEY` is set. Without it they are stored in
  plaintext, so set it in any shared or production deployment.
- **Chromium's debugging port** listens on loopback only. Do not publish it.
- **Human takeover** pauses a slot for a person to drive it. Pauses auto-release
  after `MICROOS_PAUSE_MAX_S` (default 1800 s).

## Hardening checklist

1. Set `MICROOS_VAULT_KEY`.
2. Use `MICROOS_KEYS` / `MICROOS_KEYS_FILE` with per-tenant quotas instead of a
   single shared `MICROOS_TOKEN`.
3. Put the service behind TLS (a reverse proxy or your platform's edge).
4. Use worker mode for any instance reachable by other applications.
5. Set a container memory limit (the image already runs as a non-root user).
