# Working in this repo

Before you push to a pull request, rehearse its checks on your own machine and push once they
pass. Every push starts paid builds in AWS, and a push that fails is paid for in full.

```bash
# from the root of this repo
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt -c constraints-dev.txt
python -m specter_pipeline.rehearse ci.ci_stack:CI_GATES --skip ec2-smoke
```

* `ec2-smoke` tests the CodeBuild EC2 image itself, so it cannot pass anywhere else.
* Add `--working-tree` to rehearse before committing. Without it the rehearsal runs `HEAD`.
* `tests/test_make_and_pip_guards.py::test_the_prelude_settings_survive_a_stall_that_a_short_timeout_does_not`
  depends on pip's wording and on the network path. If it is the only failure and it also fails on
  `main` on your machine, say so in the pull request and push.
* Collect your changes and push them together. Do not push to see whether the checks pass.
