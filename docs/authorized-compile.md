# Authorized compilation

`POST /v2/compile` continues to accept `{"plan": ...}`. Select `X-Matrix-Profile: hello-v1` for the scoped path. The default path remains available for legacy plans. Both paths reject cycles and duplicate dependencies. When several steps are ready the earliest declared step is selected.

The packaged PlanIR and WorkGraph schemas are copies of the [OS contracts at 02880eb](https://github.com/agent-matrix/matrix-os/tree/02880eb2e4d20caffa37be8c1275608104854a6e/contracts). Update both pins and rerun the integration test before changing schema versions.

## Integration

After authenticating the OS, bind `request.state.compile_scope` to a `CompileScope` built from trusted tenant, workspace, policy version and grant ID. Use Guardian's scoped `inspect` as the resolver. Supply a durable callback that saves the binding under the scope and grant ID, accepts exact replays and raises on conflict or unavailable storage. Never accept a caller-provided approval or permission record.

The wire graph remains strict. Keep paths in the protected binding. The short graph ID is for compatibility. Changes to proof, paths or rollback require a fresh approval even when that ID is unchanged.

Before scheduling, retrieve the authoritative plan and stored binding. Call `scope.verify(plan, graph, binding)` and compare the returned digest with the task's graph digest. The worker must enforce the recorded paths, task limits, stop, sandbox and Treasury admission independently. An inability to enforce any of them blocks dispatch. Roll back by removing profile routing and quarantining outstanding graphs until reapproved.

## Offline verification

Run `PYTHONPATH=.:../matrix-os:../matrix-guardian/src python -m pytest -q tests/test_lm_compile_equivalence.py` with OS at the pin above and Guardian at `7345e317f0fe24b870d1835492fd34cfef824eb5`. The joint case crosses the OS Architect client, Guardian record and OS Hive payload projection. It stops before the driver. Its in-memory record callback is only a fixture.
