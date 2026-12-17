# Releasing Graphite

This is a fail-closed maintainer checklist. Stop when a prerequisite or gate fails,
resolve the cause, and repeat the complete affected gate.

## Current release model

Graphite releases are prepared by a maintainer and PUBLISHED BY CI FROM THE APPROVED
TAG. `.github/workflows/publish.yml` (workflow_dispatch only) checks out
`refs/tags/vVERSION`, asserts the tag points at the approved commit, builds the wheel
and sdist with the tool versions pinned in `release-build-constraints.txt`, refuses to
continue unless both digests equal the ones a maintainer reviewed and pinned in the
workflow, attaches the artifacts to the GitHub Release, and publishes to PyPI by Trusted
Publishing with PEP 740 attestations. The attestation is true because the workflow built
the bytes; the digest guard is what makes "the bytes are the reviewed ones" a measured
fact rather than an assumption. This guide does not authorize publication: the dispatch
is a deliberate act by a maintainer, and nothing in this repository can trigger it.

The first annotated tag, `v0.2.0` (2026-08-07), predates every gate below and must not
be cited as a released artifact. Releases 0.3.0 through 0.5.3 published artifacts the
maintainer had built locally; from 1.0.0 the published bytes are CI's.

Note what a release is FOR here, because the answer is not only publication. Every
consumer on this machine runs an installed wheel, so a fix on `main` reaches none of
them until it is released and deployed. (Through 0.2.1 they all imported one editable
install of the development tree instead, so a saved file reached every one at once
with no previous version to return to; see "Retention and rollback".) A retained,
hash-recorded artifact is what makes a deploy recoverable: rollback is "reinstall the
last known-good wheel", which is only possible if that wheel was built and kept.
Building into a scratch directory and discarding it satisfies the gate below and
leaves the gap open.

Releases are model-independent. No LLM or other model access is required, and model
output is not release evidence. Run Graphite checks with model integration disabled.

Maintain a release evidence record containing the approved version and destination,
commit SHA, annotated tag object SHA, artifact SHA256 hashes, build-tool versions,
dependency snapshot source and hashes, verification results, and publication result.
Keep credentials and other secrets out of that record.

## Preconditions

Use an isolated release environment with Python 3.11 or newer and Git. Confirm the
semantic version and scoped release notes have been agreed. Confirm the intended remote
and release branch. Build tools and dependencies must come from sources approved before
the release.

The command examples target PowerShell and POSIX-like shells only where their semantics
are shared; activation commands remain shell-specific. Before use, the operator must
replace every path token with a resolved absolute path using normalized forward slashes.
This applies to `CHECK_DIR`, `ARTIFACT_DIR`, `WHEELHOUSE_DIR`,
`DEPENDENCY_MANIFEST`, `SMOKE_DIR`, `WHEEL_PATH`, `SDIST_PATH`, and
`RELEASE_NOTES_PATH`. Substituted paths must exclude whitespace, newlines or other
control characters, and shell metacharacters. Validate every substituted value, retain
the quotes shown below, and stop if a path violates this policy. These examples do not
claim universal shell neutrality.

Run these non-destructive checks:

```text
git status --short
git branch --show-current
git remote -v
git fetch --tags origin
git rev-list --left-right --count origin/main...HEAD
```

The first command must produce no output. The branch and remote must match the approved
release target, fetching tags must succeed, and both divergence counts must be zero.
Replace `main` if the approved release branch differs. Stop for a dirty worktree,
unexpected branch or remote, fetch failure, or nonzero divergence. Do not force reset or
force push to make these checks pass.

## Prepare the version

There is exactly ONE authoritative source. Set the agreed semantic version, without a
leading `v`, in `__version__` in `src/graphite/__init__.py`.

`pyproject.toml` declares `dynamic = ["version"]` and reads that file through
`[tool.hatch.version]`. It must NOT carry a `[project].version` field. Re-adding one is
not a harmless duplicate: Hatchling refuses to build a field declared both statically
and dynamically, so the next build aborts in `_get_version` rather than producing a
mismatched artifact.

The single source is deliberate. `importlib.metadata` reports whatever was written into
the installed metadata at install time, so a version set only in `pyproject.toml` reaches
a consumer only when someone reinstalls. `graphite --version` reads
`graphite.__version__` for that reason, and reports a `stale-install` line when the
installed metadata disagrees — which is how a development checkout and an installed
build are told apart at all.

Review the complete diff and confirm no unrelated changes exist, and that
`pyproject.toml` still declares the version dynamic:

```text
git diff -- pyproject.toml src/graphite/__init__.py
git status --short
python -c "import tomllib, pathlib; d = tomllib.loads(pathlib.Path('pyproject.toml').read_text(encoding='utf-8')); assert 'version' not in d['project'], 'static [project].version present; the build will abort'; assert 'version' in d['project'].get('dynamic', []), 'version is not declared dynamic'; print('version source OK:', d['tool']['hatch']['version']['path'])"
```

## Verification gates

Run from the repository root in the isolated environment. Global Graphite options must
precede the subcommand; the repository path is the positional argument to `scan` and
`build`.

Prefer an approved external temporary workspace for generated output and cache. If
policy requires a repository-contained disposable directory, resolve its path first,
confirm its identity and containment, confirm it is absent or empty, and expect it to
appear in `git status --short` because these release directories are not guaranteed to
be ignored. After verification, clean it with a safe operation appropriate to the
current shell, re-check containment before any removal, and require a clean status. No
generic recursive-delete command is provided by this guide.

In the commands below, `CHECK_DIR` is the policy-compliant path to a verified-fresh
external directory named for this release. Do not add angle brackets.

```text
python -m ruff check .
python -m pytest
python -P -m graphite --help
python -P -m graphite scan --help
python -P -m graphite build --help
python -P -m graphite validate --help
python -P -m graphite --llm none --output-dir "CHECK_DIR/graph-out" --cache-dir "CHECK_DIR/cache" scan .
python -P -m graphite --llm none --output-dir "CHECK_DIR/graph-out" --cache-dir "CHECK_DIR/cache" build .
python -P -m graphite validate --graph-json "CHECK_DIR/graph-out/graph.json" --json
```

The build must create valid deterministic JSON, Markdown, and HTML at `graph.json`,
`GRAPH_REPORT.md`, and `graph.html` in that output directory without optional model
access. Build again into a different verified-fresh directory and compare outputs.
Inspect them for unexpected repository data or unsafe absolute paths. Stop on any lint,
test, CLI, graph-validation, unsafe-path, nondeterminism, or artifact failure.

## Build and inspect artifacts

Graphite uses the Hatchling backend declared in `pyproject.toml`. The build frontend and
Hatchling versions are pinned in `release-build-constraints.txt`, and BOTH builds -- the
maintainer's local one below and CI's -- install from that file, so a digest computed
here is comparable with one computed on a runner:

```text
python -m pip install -c release-build-constraints.txt build hatchling
```

Bumping a pin is a reviewed change to that file; the publish digest guard then proves
the new tools still reproduce the reviewed bytes. Never allow a release build to
download unreviewed tooling.

Record the installed tool versions without changing the environment:

```text
python -c "import importlib.metadata as m; print('build', m.version('build')); print('hatchling', m.version('hatchling'))"
```

Choose a unique external output path named for the version. Resolve it and confirm it is
the intended location. It must be absent or a verified fresh empty directory. Stop if it
contains anything; never silently reuse or delete unknown content. Substitute that path
for `ARTIFACT_DIR` and build without network-capable isolation:

```text
python -m build --no-isolation --sdist --wheel --outdir "ARTIFACT_DIR"
```

The build must produce exactly one wheel and one source distribution matching the
approved version, normally `graphite_code-VERSION-py3-none-any.whl` and
`graphite_code-VERSION.tar.gz` -- note the DISTRIBUTION name (`graphite-code`, because
PyPI's `graphite` belongs to another project) normalised to underscores, not the
import package name. Stop for extra, missing, or mismatched artifacts. Resolve the
actual files as the policy-compliant `WHEEL_PATH` and `SDIST_PATH`, then list both:

```text
python -m zipfile --list "WHEEL_PATH"
python -m tarfile -l "SDIST_PATH"
```

Using an archive viewer in a separate verified-fresh inspection directory, inspect the
wheel's `METADATA` fields `Name`, `Version`, and every `Requires-Dist`, plus
`entry_points.txt`. Verify the wheel contains the expected `graphite` Python sources,
`graphite/ts_resolver.mjs`, and package metadata. Verify the sdist contains the expected
source and build files. Both archives must exclude credentials, caches, VCS files,
local configuration, scratch output, and absolute developer paths.

The `artifact` gate enforces the last of those for **both** archives:
`scripts/verify_artifact.py` scans each one's content for a path that names one
developer's machine. It matches the SHAPE of such a path rather than a list of
paths, so it fires on a CI runner as well as on the machine that built the
artifact -- a list derived from the running machine can only ever see that
machine. A path under a root the repository writes as an example (the README's
example projects root, the placeholder user profiles the fixtures use) is not a
developer's path, and is allowed.

The digests that get PINNED in `publish.yml` are CI's: the `artifact` job of the CI run
on the release commit builds twice with the same pins, proves the two builds
byte-identical, prints `dist.sha256`, and keeps `dist/` as a workflow artifact for 90
days. Dispatch that workflow a second time on the same commit and confirm the second run
prints the same digests -- two runs agreeing is what "CI reproduces CI" means, and the
publish job's digest guard then proves it a third time before any upload.

The local build is the SECOND source, compared by CONTENT rather than by digest.
Download the CI artifact and run:

```text
python scripts/compare_dist.py "ARTIFACT_DIR" "CI_DIST_DIR"
```

It exits 0 only when every wheel member (name, CRC, size, mode, timestamp) and the
decompressed sdist are identical; a content difference is a stop condition. Archive
digests are NOT expected to match across operating systems, and the reasons are not
content: the zip central directory records `create_system` (0 on Windows, 3 on Unix)
for every member, and the deflate stream depends on the platform's zlib. Measured at
`cd0f528`: a Windows build (CPython bundling zlib-ng 1.3.1) and an ubuntu-latest build
(zlib 1.3.2) had 111 wheel members of different compressed size, identical CRCs, and a
byte-identical decompressed sdist. Before that, the working copy also carried CRLF in
files hatchling packages -- a real content difference -- which `.gitattributes` and a
normalised checkout removed; `compare_dist.py` is what tells the two cases apart.

Compute and record a SHA256 hash for each local artifact as well, for the evidence record.
Paths are quoted shell arguments and are never embedded in Python source:

```text
python -c "import hashlib, pathlib, sys; p = pathlib.Path(sys.argv[1]); print(hashlib.sha256(p.read_bytes()).hexdigest(), p)" "WHEEL_PATH"
python -c "import hashlib, pathlib, sys; p = pathlib.Path(sys.argv[1]); print(hashlib.sha256(p.read_bytes()).hexdigest(), p)" "SDIST_PATH"
```

Smoke testing requires a maintainer-approved, hash-verified dependency snapshot and
offline wheelhouse prepared before release. Record its source and hashes. No dependency
lockfile is currently claimed to be checked in; absence of an approved snapshot is a
stop condition. Create a fresh virtual environment in an approved external temporary
workspace, activate it using the current shell, and install dependencies offline. In
the example, use the validated path tokens defined above:

```text
python -m venv "SMOKE_DIR"
# POSIX shell activation:
. "SMOKE_DIR/bin/activate"
# PowerShell activation:
& "SMOKE_DIR/Scripts/Activate.ps1"
python -m pip install --no-cache-dir --no-index --find-links "WHEELHOUSE_DIR" --require-hashes -r "DEPENDENCY_MANIFEST"
python -m pip install --no-index --no-deps "WHEEL_PATH"
python -m pip check
```

The dependency snapshot may be generated from an approved requirements or constraints
process, but every resolved artifact must be verified; broad minimum bounds from
`pyproject.toml` must not be resolved from a public index during release smoke testing.

From outside the Graphite source tree, verify the installed version and imports, inspect
the installed console-script registrations, and exercise the base `graphite` script:

```text
python -c "import graphite; print(graphite.__version__)"
python -c "import importlib.metadata as m; print(sorted(e.name for e in m.entry_points(group='console_scripts') if e.name.startswith('graphite')))"
graphite --help
```

The printed version must exactly match the approved version, and the registrations must
match the wheel's inspected `entry_points.txt`. Do not start `graphite-mcp` as a help
probe: it is a protocol server rather than a help-style CLI.

The approved snapshot must include the `mcp` extra, installed into the same environment
as the wheel. That layout -- mcp and networkx in the same site-packages as graphite -- is
what pip produces for an ordinary install, and it is the one the test suite cannot
build: the suite runs from `src/`, where the dependencies live elsewhere. 1.9.2 shipped
a deep MCP probe that refused in exactly this layout while every test passed. CI's
`artifact` job now checks it for every pull request and every push to `main`; check it
here too, on the bytes being released.

Create a small temporary Git repository under the approved smoke workspace with one
small Python file. From that repository run:

```text
graphite --llm none --output-dir graph-out --cache-dir cache scan .
graphite --llm none --output-dir graph-out --cache-dir cache build .
graphite validate --graph-json graph-out/graph.json --json
graphite doctor --deep --json .
```

Confirm valid JSON, Markdown, and HTML. In the doctor report, `deep` must be true and the
check with code `deep_mcp` must be present and read `ready`. Read the payload, not
doctor's exit status: other checks are legitimately degraded in a throwaway repository,
and a degraded MCP probe does not change the exit status either. Retain artifact hashes
and results in the release evidence. Clean disposable areas only after resolving and re-verifying their identity;
then require `git status --short` to be clean in the release checkout.

## Tag and publish

Explicitly enumerate every approved candidate file. Stage the two version files and each
approved release-note or documentation file by name; never use `git add .`. In the
example, `RELEASE_NOTES_PATH` follows the path policy above and may be repeated for
multiple approved files. Omit it only when there are no approved release-note or
documentation changes:

```text
git add pyproject.toml src/graphite/__init__.py "RELEASE_NOTES_PATH"
git diff --cached --check
git diff --cached
git commit -m "release: prepare vVERSION"
git status --short
```

Review the staged diff before committing. After the commit, status must be empty. Record
the commit SHA. Immediately before tagging or pushing, repeat the remote, divergence,
and cleanliness checks:

```text
git fetch --tags origin
git rev-list --left-right --count origin/main...HEAD
git status --short
git rev-parse --verify --quiet refs/tags/vVERSION
git ls-remote --exit-code --tags origin refs/tags/vVERSION
```

Replace `main` if needed. Fetch must succeed and status must be empty. The left-hand
(remote-only) divergence count must be zero; the right-hand (local-only) count must equal
the explicitly reviewed unpublished release commits, normally the single release commit.
Any unexpected count is a stop condition. Exit 1 from the local-tag check means the tag
is absent; exit 0 means it exists, and any other result is inconclusive. For `git ls-remote
--exit-code`, exit 2 means no matching remote tag; exit 0 means the tag exists, while any
other failure is inconclusive. Stop unless absence is conclusively established. Also
confirm through the approved destination-specific mechanism that the approved version is
not already published or reserved and is eligible for publication; inability to prove
all three conditions is a stop condition.

Only then create the annotated tag, record its tag object SHA, and push the approved
branch followed by the tag:

```text
git tag -a vVERSION -m "Release vVERSION"
git rev-parse vVERSION
git push origin main
git push origin vVERSION
```

Never force push. Publication to PyPI or another index may use only a separately approved
mechanism from a secure environment with scoped credentials. Never place tokens in
command-line arguments, shell history, repository files, or logs.

**An index IS configured as of 2026-08-14: PyPI, distribution `graphite-code`.**
Publication runs from `.github/workflows/publish.yml` by Trusted Publishing (OIDC),
`workflow_dispatch` only. There is no API token in this repository, in any secret, or on
any maintainer machine — the credential is minted per run and expires in seconds, which
satisfies the paragraph above by having no long-lived secret to mishandle.

From 1.0.0 the workflow BUILDS: it checks out `refs/tags/vVERSION`, asserts
`git rev-parse HEAD` equals `APPROVED_COMMIT`, installs the pinned tools, builds, runs
`scripts/verify_artifact.py`, and stops unless both digests equal `WHEEL_SHA256` and
`SDIST_SHA256`. Only then does it attach the two files to the GitHub Release for the tag
(creating the release if absent, refusing to overwrite an existing asset) and publish
with `attestations: true`. These are three jobs, each holding only the permission its
own steps need: `build` (`contents: read`) builds and verifies, then keeps `dist/` as a
run artifact; `release-assets` (`contents: write`) re-verifies and attaches;
`publish` (`id-token: write`, the Trusted Publishing credential) re-verifies and
uploads. No job that installs or builds anything can mint the credential. Releasing a
new version therefore means, in this order:

1. Commit the version bump (`release: prepare vVERSION`) and push `main`; wait for the
   CI run on that commit and read `dist.sha256` from its `artifact` job.
2. Build locally with the same pins (above) and confirm both digests agree.
3. Edit `APPROVED_VERSION`, `APPROVED_COMMIT` (the full SHA of the prepare commit),
   `WHEEL_SHA256` and `SDIST_SHA256` in `publish.yml`; commit
   (`release: approve vVERSION for publication`) and push. Digests pass through review,
   never through a dispatch form.
4. Tag the PREPARE commit (`git tag -a vVERSION -m "Release vVERSION" PREPARE_SHA`)
   and push the tag. The workflow file GitHub runs on dispatch is the one on the default
   branch, which now carries the approval; the code it builds is the tag's.
5. Dispatch `publish.yml` with `version=VERSION`. A tag at the wrong commit, a digest
   mismatch, or an already-attached asset stops the run before any upload.

After publishing, verify from the INDEX rather than from this checkout:

```text
python scripts/verify_published_release.py VERSION --wheel-sha256 <from EVIDENCE.md>
```

Run it BEFORE publishing as well. Every arm must fail while the version does not exist —
that negative control is what makes the throwaway venv's isolation from this checkout a
measured fact instead of an assumption.

The digest is the load-bearing arm and the only one that may be omitted. Omitting it is
legal, and the run then reports `1 arm(s) never ran` and exits 0 having compared no bytes
— read the arm counts, not just `OVERALL`. An expected digest that is present but is not
64 hex characters is a FAIL that says `malformed`, which is a different diagnosis from a
substituted wheel. `tests/test_verify_published_release.py` holds every arm to this,
including the ones that only fire on a bad release.

## Retention and rollback

Every build that was ever deployed must be retained, with its SHA256 and an
evidence record, in a store **outside** this repository. Artifacts kept inside
it are destroyed by `git clean -xdf` and absent from a fresh clone — precisely
when a rollback is wanted. The store lives at
`$GRAPHITE_PROJECTS_ROOT/.graphite-releases/`, one directory per version plus an
`index.md` recording what is currently deployed. Named through the variable
rather than as a literal: this file ships inside the sdist, so an absolute path
here is the maintainer's layout published as if it were policy.

This is not bookkeeping. Rollback means "reinstall the last known-good wheel",
and that is possible only for a wheel somebody kept. A build directed at a
scratch directory satisfies the gate above and leaves the gap open.

Through 0.2.1 consumers imported Graphite from one shared editable install
pointed at the development tree, so a saved file was live for all of them with
no build and no boundary. **That stopped being true at 0.3.0**, which ships as a
built wheel: `graphite.__file__` resolves under `site-packages` and no editable
`.pth` survives. The retention rule did not weaken — it got sharper. A fix now
reaches nobody until a release is cut, so the store is the only record of what
consumers are actually running, and `index.md`'s "Currently deployed" section is
the only place that distinguishes it from what is on `main`.

From 1.0.0 the retained artifact is DOWNLOADED from the GitHub Release after publication
and digest-checked against `EVIDENCE.md` before it is stored -- the store holds what was
published, not a local sibling of it. The maintainer's local build stays in the evidence
record as the second digest source, nothing more.

Rolling back, in an environment that already has the runtime dependencies:

```text
python -m pip install --force-reinstall --no-deps "STORE_DIR/graphite_code-VERSION-py3-none-any.whl"
```

Returning to live development:

```text
python -m pip install -e REPO_DIR
```

Verify each artifact's SHA256 against its evidence record before installing it,
and confirm the switch by the resolved module path rather than by the version
string — both states report the same version, so the version cannot distinguish
them:

```text
python -c "import graphite; print(graphite.__file__)"
```

A deploy -- installing a release on this machine -- is read back the same way, and then
exercised: from a repository, `graphite doctor --deep --json .` must report `deep_mcp`
as `ready`. Record that result in the store beside the version and fingerprint
readback. Until 1.9.3 the readback stopped at the version, so an MCP probe that refused
on every run with mcp beside graphite shipped unseen in every wheel from 0.3.0, the first
one deployed, through 1.9.2.

Run every `graphite` command of a readback from a repository, as `python -P -m graphite`
so the working directory cannot shadow the package. The `python -c` checks above are the
only part to run from a neutral directory. Through 1.9.3 a `graphite` command typed in a
folder that is in no repository registered that folder as open: typed in a drive root --
where deploy steps run to keep the checkout off `sys.path` -- it put the whole drive under
daemon supervision, and every build of it timed out until the marker expired an hour
later. A release with the fix no longer does that, but the installed version during a
deploy is the old one, so the rule holds for the readback either way.

Prove a rollback path in a throwaway virtual environment before relying on it,
and prove the return as well. An untested recovery step is not a recovery step.

## Close what the deploy fixed

A behaviour issue closes, and the agent-channel round behind it is marked `done`, only
after the release is deployed and the fix is measured on the installed wheel. Each needs
two answers: the fix is present, and the problem it existed for is gone.

Keep the round and the issue linked from the start. When an issue is filed from a round,
write the issue's number into the round's status reason in the same step. Name both in
the fix commit's subject: `fix(hooks): ... (#80, channel round 319)`.

Then, from the repository on `main`:

```text
python -P scripts/round_sweep.py
```

It must end `RESULT: PASS` (exit 0). Exit 1 names each round addressed to
`graphite-agent`, from round 301 on, that is not `done`, `blocked` or withdrawn and
names no open issue:

- `unlinked`: the round names no issue at all;
- `issue-closed`: every issue it names is closed.

Settle each one: measure and mark it `done`, or file an issue for the work that remains
and write its number into the round. Exit 2 means an input could not be read; that is
not a pass.

The check judges a round by whether it names an open issue, not by whether some link
can be found to excuse it. Round 321 was filed as #90, fixed in 1.4.0, and #90 was
closed. But no text anywhere put the two numbers together, so the round stayed
`acknowledged` for seven weeks and a link-following check would have passed it. To see
the check fail on a checkout or machine where it has not run before, replay that moment:
`--as-of 2026-10-26T00:00:00Z` must report round 321 `unlinked`.

## Verify and recover

Verify the remote branch commit and annotated tag object against the release evidence.
If published, download the destination artifact into a new isolated environment, verify
its SHA256 digest and provenance when provided, and repeat archive inspection and smoke
testing. Do not use the local build as evidence that the published artifact is correct.
`scripts/verify_published_release.py <version> --wheel-sha256 <approved digest>` does
this from the index in six arms and prints `OVERALL: PASS` only when all six pass; run it
before publication as the negative control (every arm must fail) and after. Its
provenance arm reads the PEP 691 Simple JSON index — the legacy
`/pypi/<project>/<version>/json` endpoint never carries provenance — so a checkout older
than that fix reports 5 of 6 on an attested release; confirm with
`https://pypi.org/integrity/<project>/<version>/<file>/provenance` (HTTP 200 with the
bundle) before reading that as a missing attestation. The index lags uploads by minutes:
a lone listing failure with the digest arm passing is propagation, not a failed release.

Recovery depends on the completed state:

- Before any push, a local tag may be deleted and recreated only after fixing the issue
  and repeating all gates.
- If the branch push succeeds but the tag push fails, verify the remote branch is the
  recorded commit, diagnose the tag failure, then push that same verified tag. Do not
  create a replacement commit or tag merely to retry transport.
- If the tag push succeeds but publication fails, verify the remote commit and tag object
  identity, fix the publication mechanism, and publish the already-recorded artifacts.
  Never recreate or move a public tag.
- If immutable publication succeeds but a release page or later verification fails, do
  not repeat the successful publication. Verify exact artifact identity and resume only
  the incomplete destination-specific step.
- After publication, never reuse a released version or overwrite it. Use the approved
  yank or revocation process when appropriate, then prepare a new patch release.
- For suspected credential or artifact compromise, stop, revoke or rotate affected
  credentials, preserve audit evidence, notify appropriate parties through approved
  private channels, and complete an incident review before resuming.
