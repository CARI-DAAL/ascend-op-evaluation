# External CANNBench method adapter

This independently installable package carries the existing fixed-source
comparator, measurement and full-harness method bridge. Prepare fixed-source
bundles with `ascend-op-eval-cannbench-prepare --help`. Register generated method
packages through `ascend-op-eval methods`.

See [bundle documentation](src/ascend_op_eval_adapter_cannbench/bundle/README.md)
for exact upstream provenance, CPU qualification and NPU qualification gaps.
The 910C softmax harness pins framework 1.0.0 and task data 2.1.0.
The separate CPU checker and measurement examples retain their older pins.
