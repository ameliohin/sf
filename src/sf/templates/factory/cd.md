# CD conventions

How this repo builds and deploys, for the factory's `pipeline` tasks (ARCHITECTURE.md §10).
SF writes workflows only if `.factory/config.yaml` has `cd: {write_workflows: true}`, and a
person approves every workflow change. Replace the examples below with this repo's rules.

## Environments

- `staging`: deployed on every merge to `main`.
- `production`: deployed after staging, through the `production` GitHub Environment, which
  has required reviewers. Never approve or bypass them in a workflow.

## How a package deploys

- One workflow per deployable package: `.github/workflows/deploy-<package>.yml`.
- Trigger: `push` to `main` with `paths:` limited to the package (and the packages it
  depends on).
- Jobs: `test` (the package's tests), then `deploy-staging`, then `deploy-production`.
- Build with the reusable workflow `.github/workflows/build.yml` (`uses:` with the package
  path as input) rather than repeating the steps.

## Secrets

- Per environment, named `<SERVICE>_DEPLOY_TOKEN`. Never in files; list new ones in the
  pull request so people create them.

## Actions

- Only `actions/*` and `docker/*` actions, pinned to a full commit SHA with the version in
  a comment: `uses: actions/checkout@<sha> # v4`.
- `permissions:` at the top of every workflow, as narrow as possible (`contents: read`).
