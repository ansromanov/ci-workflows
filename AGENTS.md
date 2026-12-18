# ci-workflows agent instructions

Shared GitHub Actions pieces (reusable workflow + composite actions + their Python scripts) for the
maintainer's repositories. Public and generic: no project names, no private references in code,
issues or pull requests.

- Behaviour lives in `scripts/*.py`, covered by `tests/` (`python3 -m unittest discover -s tests`). Write
  the failing test first. Network and API calls stay in the thin `main`/`api` layer.
- Actions pin third-party actions by commit SHA. Callers use the moving `v1` tag; do not move it, the
  maintainer does after a merge. Do not edit versions or changelogs.
- Never push to `main`: branch, pull request with `Closes #N`, Conventional Commit title.
