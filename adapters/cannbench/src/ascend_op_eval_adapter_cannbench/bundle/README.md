# Fixed public CANNBench method examples

The full softmax harness uses framework 1.0.0 and task data 2.1.0 from
[commit 53ea611a](https://github.com/hicann/cann-bench/tree/53ea611a1b88da922b82812f2721dd0b2fa33476).
The standalone CPU checker and CSV measurement below use their historical
framework 1.0.0 / task data 2.0.0 source pin
`f0488d95b4d44a6a0da1b8cd99e91fbd06181962`. Each registered package
has its own immutable method reference. Previously admitted evaluations retain
their original source, dependencies and parameters.

## CPU-qualified components

- `checker.method.json` invokes byte-identical upstream `compare_tensors`, with
  actual/reference/optional native-reference Tensor documents. It supports the
  comparator's per-dtype `custom_thresholds`; defaults use the pinned tables.
- `measurement.method.json` invokes the actual `KernelDetailsStrategy` against
  an input `kernel_details.csv`. It preserves **sum of per-kernel medians** and
  does not substitute Event timing or mean-of-call-totals. Its samples are the
  upstream per-kernel medians, explicitly labelled, with original CSV retained.

Use `custom_method_eval.py upload --manifest ...` and named artifact inputs as
in the service guide. The checker descriptor pins `torch==2.9.0+cpu`, the local
validation environment. A different runtime needs a deliberately updated
descriptor/version and requalification, not an invisible dependency fallback.

The Tensor document format is a nonempty `outputs` list of objects with dtype,
data and optional shape. Multiple tensor outputs and integer values are supported.
The strings `nan`, `+inf`, `-inf` encode special floating values without nonfinite
JSON literals. Arbitrary tensor layouts, aliases and opaque pickles are not this
example's data transport. Use the full harness for actual task hooks and layouts.

The upstream scalar `threshold` argument is not an effective per-output override
in this snapshot: per-output comparisons select their dtype's threshold instead.
The package deliberately exposes the effective `custom_thresholds` map and rejects
an unknown scalar threshold parameter. This is why source-level consumption tests
are required even when a field appears in upstream documentation.

`vendor/` retains exact upstream module bytes, copyright headers and LICENSE.
`vendor/provenance.json` records source paths and SHA-256 values. Namespace
initializers are local; no upstream algorithm was rewritten.

## Register the 910C softmax harness

Prepare the package once per qualified worker runtime. Obtain the fixed commit
in a local checkout. On the target worker, generate the exact package lock with
the adapter installed in its evaluation interpreter.

```bash
python - <<'PYTHON' > worker-packages.json
import importlib.metadata
import json
from ascend_op_eval_adapter_cannbench.bundle.prepare_harness import REQUIRED_RUNTIME_PACKAGES
print(json.dumps({name: importlib.metadata.version(name) for name in sorted(REQUIRED_RUNTIME_PACKAGES)}))
PYTHON
ascend-op-eval-cannbench-prepare --upstream /path/to/cann-bench \
  --runtime-packages worker-packages.json --output ./softmax-method
```

The packer checks Torch 2.10.0 (or the x86 CPU wheel 2.10.0+cpu),
torch-npu 2.10.0.post4 and triton-ascend 3.2.1. The descriptor requires
`npu`, `process-isolation` and `soc-ascend910_93` capabilities as well as
the declared packages and build tools. The worker needs a compatible CANN
runtime. At execution the bridge checks the assigned device with the pinned
framework's hardware detector, builds the bundled native warmup helper, and
uses a private venv for both the helper and the candidate wheel.

The archive is built from Git objects. It includes the framework, scripts,
`tasks/level2/softmax`, hardware metadata and `tasks/suite_manifest.json`
used by the upstream baseline fallback rules. The package binds the ordered
dependency chunk hashes, complete archive hash and task file identities.
A candidate can be uploaded separately with no change to the method digest.

Use the formal client against the selected instance. Set
`ASCEND_OP_EVAL_CLIENT_URL` and `ASCEND_OP_EVAL_CLIENT_CAPABILITY_FILE`.
The examples use Bash and jq.

```bash
set -euo pipefail
method() { python -m ascend_op_eval_client.methods "$@"; }
for chunk in ./softmax-method/upstream*.bin; do
  method artifact-upload --file "$chunk" > /dev/null
done
method_ref=$(method upload --manifest ./softmax-method/method.json | jq -er .method_ref)
candidate_ref=$(method artifact-upload --file candidate.tar.gz --media-type application/gzip | jq -er .artifact_ref)
jq -n --arg ref "$candidate_ref" '{candidate:$ref}' > inputs.json
method submit --method "$method_ref" --inputs inputs.json --deadline-seconds 3600 \
  --no-wait --save-handle handle.json
method recover --handle handle.json --wait-seconds 3600 > evaluation.json
id=$(jq -er .evaluation_id handle.json)
method output "$id" harness.json --output harness.json
final_ref=$(jq -er '"sha256:" + .final_sha256' harness.json)
method output-ref "$id" "$final_ref" --output final.json
method materials "$id" --output admitted-materials.json
```

`candidate.tar.gz` is a compressed archive of regular files in the official
Triton project layout, with `build.sh`, `setup.py` and `cann_bench/` at its
root. The candidate supplies the softmax entrypoint expected by the task proto.
The preparation command also accepts `--candidate DIR --candidate-files LIST.json`
to pack an explicit file list. Input and output artifacts are capped at 1 MiB
each. The default aggregate output budget is 1 MiB and can be raised to 2 MiB
through the existing submission limits. Intermediate reports and profiler trees
stay in scratch. Output retrieval verifies the SHA-256 and byte count.

## Parameters and result

An empty parameters object selects all 20 public softmax cases on the assigned
910C. The method fixes `execution_mode="staged"`, `operator="Softmax"` and
`no_perf=false`. A numeric `case_id` from 1 to 20 selects one case. Its
coverage and score apply to that case. The descriptor exposes the pinned CLI's
warmup, repeat, seed, input distribution, profiler level, timing strategy,
input restoration, batching and build/operator timeouts. Defaults include
3 warmup, 5 repeat, Level1, seed 0, uniform inputs, kernel_details,
perf_restore_inputs=true and batch_cases=true. The framework uses per-case
profiling when input restoration is enabled. Ambient CANN_BENCH_* scoring and
selection overrides are cleared before launch. The final report must identify
weight profile `2` and performance metric `eq3`.

A scored result has `result.method.status="succeeded"`,
`result.method.data.outcome="completed"` and a `report.verdict` of `passed`
or `wrong_answer`. The report is also saved as `harness.json`. The method
accepts a nonzero upstream exit for covered numerical mismatches when its value
matches the failed case count and the other cases have performance evidence.
Missing final output, incomplete coverage, unexpected versions, invalid
references, build/runtime errors and incomplete profiling cannot produce a
scored verdict. Inspect the method outcome, error, log tail and any retained
artifacts on these paths.

`final.json` contains the exact bytes of the official staged final JSON.
Read the operator score from `operators[].score` for `rel_path="level2/softmax"`.
The harness report carries `method_ref`, `upstream_revision`,
`framework_version`, `tasks_version`, `hardware`, `npu_arch`, `task_path`,
`task_files_sha256`, `upstream_archive_sha256`, `candidate_sha256`,
`final_sha256`, `exit_code` and `effective_parameters`. SHA-256 fields are
lowercase hex. Method and artifact references use the `sha256:` prefix.

## Verification

```bash
CANNBENCH_UPSTREAM=/path/to/cann-bench python -m pytest -q \
  tests/test_cannbench_softmax.py tests/test_external_method_examples.py \
  tests/test_packaged_method_api.py tests/test_custom_method_client.py
```

CPU tests exercise public registration and admission of the fixed package,
dependency and candidate recovery, report selection and digest lookup.
The device calls in the softmax contract test are simulated. Compiling
the helper on 910C, executing a Triton candidate, checking actual profiler
timings and comparing direct vs service scores still require device validation.
The pinned suite itself marks hardware performance revalidation as pending.
