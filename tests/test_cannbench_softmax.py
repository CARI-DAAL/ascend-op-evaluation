"""Contracts for the 910C softmax method and its pinned public task materials."""

import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
from ascend_op_eval.methods.schemas import effective_parameters
from ascend_op_eval_client.methods import package_manifest, verify_artifact
from test_api import seed_worker, trial_headers
from test_compile_check import app_with_precheck
from test_external_method_examples import CANNBENCH, module


def final_payload():
    case = {
        "status": "success",
        "rel_path": "level2/softmax",
        "operator": "Softmax",
        "accuracy": {"passed": True},
        "failure_type": None,
        "elapsed_us": 5.0,
        "perf_score": 0.5,
        "perf_collection_failed": False,
        "performance_error_msg": None,
    }
    counts = {"total_cases": 20, "passed_cases": 20, "failed_cases": 0}
    return {
        "framework_version": "1.0.0",
        "tasks_version": "2.1.0",
        "device": "npu:0",
        "result_stage": "final",
        "contains_performance": True,
        "perf_metric": "eq3",
        "score_weight_profile": "2",
        "summary": {"score_valid": True},
        "total_operators": 1,
        **counts,
        "operators": [
            {
                "operator": "Softmax",
                "rel_path": "level2/softmax",
                "score_error_code": None,
                "subprocess_failure_reason": None,
                "compilation_error": None,
                "score": 65.0,
                **counts,
                "cases": [dict(case, case_id=f"level2/softmax_{i}") for i in range(1, 21)],
            }
        ],
    }


@pytest.mark.parametrize(
    "problem",
    [
        "old",
        "intermediate",
        "partial",
        "duplicate",
        "reference",
        "unmeasured",
        "exit",
        "wrong_answer",
        "passed",
    ],
)
def test_classifies_only_scored_final_reports(problem):
    harness = module(CANNBENCH / "harness.py", "softmax_report")
    payload = final_payload()
    operator = payload["operators"][0]
    cases = operator["cases"]
    exit_code = 0
    if problem == "old":
        payload["tasks_version"] = "2.0.0"
    elif problem == "intermediate":
        payload["result_stage"] = "performance"
    elif problem == "partial":
        cases.pop()
    elif problem == "duplicate":
        cases[-1]["case_id"] = cases[0]["case_id"]
    elif problem == "reference":
        cases[0].update(status="reference_invalid", failure_type="reference_invalid")
    elif problem == "unmeasured":
        cases[0]["perf_collection_failed"] = True
    elif problem == "exit":
        exit_code = 1
    elif problem == "wrong_answer":
        cases[0].update(
            status="failed", failure_type="precision_mismatch", accuracy={"passed": False}
        )
        for record in (payload, operator):
            record.update(passed_cases=19, failed_cases=1)
        exit_code = 1
    if problem in {"passed", "wrong_answer"}:
        assert harness.final_verdict(payload, None, exit_code) == problem
    else:
        with pytest.raises(ValueError):
            harness.final_verdict(payload, None, exit_code)


def test_admitted_parameter_domain_matches_final_report_mode():
    schema = json.loads((CANNBENCH / "harness.method.json").read_text())["descriptor"][
        "parameters_schema"
    ]
    defaults = effective_parameters(schema, {})
    assert defaults["case_id"] is None and defaults["perf_restore_inputs"] is True
    for override in (
        {"execution_mode": "single"},
        {"case_id": "1"},
        {"case_id": 21},
        {"operator": "Exp"},
        {"no_perf": True},
    ):
        with pytest.raises(ValueError):
            effective_parameters(schema, override)


@pytest.mark.anyio
async def test_pinned_softmax_package_admission_and_recovery(
    tmp_path, release_catalog_files, monkeypatch
):
    checkout = os.environ.get("CANNBENCH_UPSTREAM")
    if not checkout:
        pytest.skip("set CANNBENCH_UPSTREAM to a local git checkout containing the pinned commit")
    prepare = module(CANNBENCH / "prepare_harness.py", "prepare_softmax")
    bundle = tmp_path / "bundle"
    lock = tmp_path / "cpu-contract-packages.json"
    lock.write_text(
        json.dumps(
            {
                **dict.fromkeys(prepare.REQUIRED_RUNTIME_PACKAGES, "1.0"),
                "torch": "2.10.0",
                "torch-npu": "2.10.0.post4",
                "triton-ascend": "3.2.1",
            }
        )
    )
    subprocess.run(
        [
            sys.executable,
            str(CANNBENCH / "prepare_harness.py"),
            "--upstream",
            checkout,
            "--output",
            str(bundle),
            "--runtime-packages",
            str(lock),
        ],
        check=True,
    )
    package = package_manifest(bundle / "method.json")
    frozen = json.loads(package["files"]["upstream.json"])
    blobs = {
        item["name"]: (bundle / (item["name"] + ".bin")).read_bytes() for item in frozen["chunks"]
    }
    archive = b"".join(blobs.values())
    assert hashlib.sha256(archive).hexdigest() == frozen["archive_sha256"]
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        task = "tasks/level2/softmax"
        suite = json.load(tar.extractfile("tasks/suite_manifest.json"))
        entry = next(op for op in suite["operators"] if op["path"] == task)
        for name, digest in entry["files_sha256"].items():
            assert hashlib.sha256(tar.extractfile(task + "/" + name).read()).hexdigest() == digest
            assert frozen["task_files_sha256"][task + "/" + name] == digest
        assert tar.extractfile("VERSION").read().strip() == b"1.0.0"
        assert tar.extractfile("tasks/metadata/VERSION").readline().strip() == b"2.1.0"

    candidate = subprocess.check_output(
        [
            "git",
            "-C",
            checkout,
            "archive",
            "--format=tar.gz",
            prepare.REVISION + ":examples/triton_ascend_cann_example",
        ]
    )
    app = app_with_precheck(
        tmp_path,
        release_catalog_files,
        method_capabilities=package["descriptor"]["requirements"]["capabilities"],
        engine_sandbox_config=tmp_path / "declared-only.json",
    )
    seed_worker(app)
    async with app.http as client:
        for name, data in {**blobs, "candidate": candidate}.items():
            stored = await client.post(
                "/method-artifacts",
                headers=trial_headers(),
                json={
                    "contract_version": "custom-method-v1",
                    "content_base64": base64.b64encode(data).decode(),
                    "media_type": "application/gzip"
                    if name == "candidate"
                    else "application/octet-stream",
                },
            )
            assert stored.status_code == 201, stored.text
        registered = await client.post("/methods", headers=trial_headers(), json=package)
        assert registered.status_code == 201, registered.text
        ref = registered.json()["method_ref"]
        submitted = await client.post(
            "/method-evaluations",
            headers=trial_headers(),
            json={
                "contract_version": "custom-method-v1",
                "method_ref": ref,
                "inputs": {"candidate": stored.json()["artifact_ref"]},
            },
        )
        assert submitted.status_code == 202, submitted.text
        materials = (
            await client.get(
                submitted.headers["Location"] + "/method-materials", headers=trial_headers()
            )
        ).json()
        assert materials["method_ref"] == ref
        assert verify_artifact(materials["inputs"]["candidate"]) == candidate
        assert all(verify_artifact(materials["dependencies"][k]) == v for k, v in blobs.items())

    # Run the packaged bridge with device operations replaced by a scored report fixture.
    wrapper = module(bundle / "harness.py", "registered_softmax")
    output = tmp_path / "outputs"
    output.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(wrapper, "private_python", lambda path: Path(sys.executable))
    monkeypatch.setattr(wrapper.subprocess, "check_output", lambda *args, **kwargs: "910c\n")
    raw = (json.dumps(final_payload(), indent=2) + "\n").encode()

    def simulate(command, cwd, env):
        if "kernel_eval.staged_eval" in command:
            parsed = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "from kernel_eval.staged_eval import create_parser;"
                    " import json; print(json.dumps(vars(create_parser().parse_args())))",
                    *command[3:],
                ],
                cwd=cwd,
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )
            options = json.loads(parsed.stdout)
            assert (options["task_dir"], options["operator"], options["case_id"]) == (
                str(cwd / "tasks/level2/softmax"),
                "Softmax",
                None,
            )
            assert options["perf_restore_inputs"] and options["perf_batch_cases"]
            (tmp_path / "reports/cann_final.json").write_bytes(raw)
            (tmp_path / "reports/cann_performance.json").write_text("{}")
            assert "CANN_BENCH_SCORE_WEIGHTS" not in env and "CANN_BENCH_PERF_METRIC" not in env
        return 0

    monkeypatch.setenv("CANN_BENCH_SCORE_WEIGHTS", "1")
    monkeypatch.setenv("CANN_BENCH_PERF_METRIC", "eq3_log")
    monkeypatch.setattr(wrapper, "run_logged", simulate)
    path = tmp_path / "candidate.tar.gz"
    path.write_bytes(candidate)
    request = {
        "method_ref": ref,
        "output_dir": str(output),
        "parameters": materials["effective_parameters"],
        "inputs": {
            "candidate": {"path": str(path), "sha256": hashlib.sha256(candidate).hexdigest()}
        },
        "dependencies": {name: {"path": str(bundle / (name + ".bin"))} for name in blobs},
    }
    report = wrapper.run(request)
    assert (output / "final.json").read_bytes() == raw
    assert json.loads((output / "harness.json").read_text()) == report
    assert report["final_sha256"] == hashlib.sha256(raw).hexdigest()
    assert report["candidate_sha256"] == materials["inputs"]["candidate"]["sha256"]
    assert report["method_ref"] == ref and report["verdict"] == "passed"

    incomplete = tmp_path / "missing-final"
    incomplete.mkdir()
    monkeypatch.chdir(incomplete)
    diagnostic = incomplete / "output"
    diagnostic.mkdir()
    request["output_dir"] = str(diagnostic)

    def partial_run(upstream, candidate, report_dir, manifest, parameters):
        report_dir.mkdir()
        (report_dir / "cann_correctness.json").write_bytes(raw)
        return 1

    monkeypatch.setattr(wrapper, "run_official", partial_run)
    with pytest.raises(ValueError, match="without cann_final.json"):
        wrapper.run(request)
    evidence = json.loads((diagnostic / "harness.json").read_bytes())
    assert evidence["candidate_sha256"] == report["candidate_sha256"]
    assert evidence["exit_code"] == 1 and "verdict" not in evidence
    assert not (diagnostic / "final.json").exists()
