---
name: sync-skill-repo
description: Hidden compatibility backend for publishing explicitly selected shared skills. Deterministic batch validation, testing, exact-path commit and push, named Skills CLI updates, and lock verification. Private-host mode publishes project-private skills to a designated private source repository.
disable-model-invocation: true
---

# Sync Skill Repo Backend

Use `skillcraft` for ownership and revision decisions. This hidden skill preserves explicit compatibility and owns only deterministic publication mechanics.

## Canonical batch command

```bash
uv run python <skill-root>/scripts/sync_skill_repo.py publish-batch \
  --repo <source-repository> \
  --skill <name> [--skill <name> ...] \
  [--include-path <explicit-path>] \
  [--project-root <consumer-project>] \
  [--expected-upstream-head <sha> --expected-source-head <sha>]
```

The runner validates budgets and references, runs each `scripts/tests/run.py`, stages only explicit paths, creates at most one commit, pushes once, runs `pnpm dlx skills update <name> -y` once per name from a neutral cwd, verifies matching installations and locks, and emits `sync-skill-repo.publish-receipt.v2` JSON.

Existing ahead commits require both exact head arguments. Input under `package/node_modules`, project-private source, `skills-config`, ambiguous locks, unrelated dirty paths, non-GitHub upstreams, stale heads, or missing update locks fails closed. A push followed by update failure returns `completed: false`.

## Private-host mode

```bash
uv run python <skill-root>/scripts/sync_skill_repo.py publish-batch \
  --repo <private-source-checkout> \
  --skill <name> [--skill <name> ...] \
  --private-host <git-host> \
  [--install-root <project>/.agents/skills]
```

`--private-host` authorizes exactly one non-GitHub Git host (for example an internal GitLab). The source repository origin and pushable upstream must both live on that host; anything else still fails closed. This mode exists for project-private skills whose owning project designates an independent private source repository tracked at `skills/<name>`. The Skills CLI update and lock verification are structurally unavailable on private hosts, so `--reinstall` semantics change: each `--install-root` receives an exact mirror of every published skill, verified entry by entry. Without `--install-root` the receipt records `not_managed_private` updates. `--project-root` cannot combine with `--private-host`.

## Publish to Frely

```bash
uv run python <skill-root>/scripts/sync_skill_repo.py publish <skill-dir> --frely [--dry-run] \
  [--premium <path>]...
```

The skill declares its Frely identity in SKILL.md frontmatter
`metadata.frely: {ref: username/skill-name, channel: stable|beta}`. The runner
parses that identity, runs the client denylist precheck (a `skills-config/` or
`_raw/` directory, any `*.local.yaml`/`*.local.yml`, or identity-number-shaped
text refuses locally and sends no request), validates the skill-root
`config.schema.json` against the manifest.config contract, then delegates
packaging and `skills.publish` to `frely item publish --slug <slug> --json`,
which embeds `config.schema.json` verbatim as `manifest.config`. `--dry-run`
runs only the prechecks. The receipt is `sync-skill-repo.publish-frely-receipt.v1`
JSON (with extensible `provenance` source-device/time/parent-version fields
for later bidirectional sync); a publish landing under a different ref than
declared is an error. `frely item publish` (cli 0.84.0) takes no `--manifest`
flag: declare requires/permissions through the `skills.publish` manifest
argument, or omit it to keep the previous version's manifest.

## Compatibility commands

- `register <repo>`: register a local shared source checkout.
- `publish <skill-dir>`: one-skill compatibility publication.
- `sync <skill-dir>`: copy a valid lock-managed skill to registered source.
- `refresh` and `install`: explicit recovery/first-install compatibility operations.

Do not use compatibility commands to bypass `skillcraft` ownership classification.

## Resource

- `scripts/sync_skill_repo.py`: canonical publisher and compatibility backend.
- `scripts/tests/run.py`: complete backend test entry point.
