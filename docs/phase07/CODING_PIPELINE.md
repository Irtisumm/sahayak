# Phase 7A — Coding pipeline

`apps/coding_pipeline.py` is the generic glue between a coding worker manifest
and the owner-scoped persistent workspace in `apps/project_workspace.py`. It
uses only the standard library and the existing workspace; it performs no
network access, no preview-server launch, no zip creation and no deployment.

## Functions

### `build_project_prompt(project, instruction, prior_files=None)`

Wraps `project_workspace.build_followup_prompt` so the worker:

- edits the existing project files in place in a copy of the current version;
- does not create a new project or modify `versions/`, `project.json` or
  `current`;
- receives the existing file list (`prior_files` as a sequence of paths or a
  mapping whose keys are paths; omitted when `None` and the current version is
  listed from disk);
- is asked to return a JSON manifest with `ok`, `summary`, `spend`, `partial`,
  `partial_reason` and `artifacts`.

Each manifest artifact must provide `path` (absolute host path),
`relative_path` (POSIX project path), `size` and `sha256`. The manifest must
list every file that should exist in the new version: omitted files are not
carried into the new immutable version, so a follow-up worker includes the
full resulting file set.

### `commit_manifest_artifacts(project, artifacts, *, message=None, root=None, source_root=None)`

Accepts a manifest mapping with an `artifacts` list, a sequence of artifact
mappings/objects, or a `{relative_path: content}` mapping. `project` may be
workspace metadata (`create_project`/`load_project` result) or a project
directory path; `root` overrides the inferred project store root.

All artifacts are validated before a version is created:

- source path must be absolute, a regular file, not a symlink/junction, and
  non-empty; declared `size`/`sha256` must match when present;
- destination paths are POSIX, project-relative, free of `..`, absolute/UNC/
  Windows paths, reserved names and credential-like names (`.env`, keys,
  tokens, `credentials.*`, etc.), using `apps.project_workspace` helpers;
- duplicate and file/directory-conflicting destinations are rejected;
- when `relative_path` is omitted, it is derived from the common artifact
  directory, a workspace `.staging/<id>/` directory, or `source_root`.

Validated files are copied into a temporary staging directory and committed
through `project_workspace.commit_version`, producing the next immutable
`versions/<n>` directory and updating `project.json`/`current`. On any failure
no version or pointer change is left behind. The returned version record is
augmented with `pipeline_schema` and an `artifacts` list containing
`relative_path`, `path`, `size`, `sha256` and `verified`.

### `validate_static_site(files)`

Accepts a mapping of relative paths to text/bytes, a directory path, or a
sequence of paths/manifest entries. Raises `StaticSiteValidationError` with
`.errors` and `.report` when:

- root `index.html` is missing or any file is empty (whitespace-only text is
  empty);
- an HTML `link rel="stylesheet"` or `script src` local reference is missing,
  escapes the site root, uses a backslash/unsupported scheme, or points to an
  empty asset;
- any text asset contains an absolute local path (`file://`, Windows drive,
  UNC, home-relative `~/`, or POSIX system/user roots such as `/Users/...`,
  `/home/...`, `/tmp/...`, `/workspace/...`).

Root-relative web references like `/assets/app.js` are resolved from the site
root. External `http(s)` references are not fetched. On success it returns a
report with `schema`, `ok`, `index`, `files`, `assets`, `references` and
`total_bytes`.

### `build_preview_plan(project, *, root=None)`

Reads the current committed version and returns a descriptive local preview
and zip plan: `schema`, project/version metadata, file list with sizes/hashes,
`preview` (`mode: "local_static"`, loopback `127.0.0.1:8000` command, optional
static validation result), `zip` (planned destination under
`<project>/previews/<project>-v<n>.zip`, `write_now: false`), and `deployment`
with `public: false`, `external: false`, `performed: false` and
`requires_owner_approval: true`. It never starts a server, writes a zip,
uploads, or deploys; public deployment requires explicit owner approval.
Projects without a committed version raise `CodingPipelineError`.

## Integration notes

- Existing `RunnerManifest` artifacts (`path`, `size`, `sha256`) can be passed
  directly; provide `source_root` (e.g. the task results directory) or extend
  artifacts with `relative_path` when the worker reports a partial file set.
- The lead owns wiring into `apps/agent_tasks.py` / `apps/worker/handlers.py`;
  this module is not called from the live task flow yet.
- Tests: `tests/test_coding_pipeline.py` covers first commit, follow-up second
  version and history preservation, unsafe/empty/mismatch rejection, static
  site validation, and the local-only preview plan.
