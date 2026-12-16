# Repository instructions

## Releases

- GitHub Actions builds and publishes release ZIPs through
  `.github/workflows/release.yml`. Do not create, attach, or offer a local ZIP as
  a release artifact unless the user explicitly requests one.
- Prepare the source changes, documentation and appropriate version metadata,
  and run `python -B -m unittest discover -s tests -v` locally. Release-package
  tests may create temporary archives as part of validation; these are not
  release deliverables.
- Do not run `scripts/package_release.py` locally to produce a release ZIP.
  Leave release artifact generation to the GitHub workflow, which publishes on
  a version-tag push or a manual dispatch from `main`. The tag must match the
  version in `manifest.json`.
- Report local validation separately from GitHub publication and installation
  in Home Assistant. A local change or version bump is not a published release.
