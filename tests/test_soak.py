"""The soak: an unhealthy application undoes its own deploy."""

import json
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Match
from test_assembly import ASM_GATES, asm_build
from test_pipeline import POST

from specter_pipeline import Assembly, DeployStep, Ec2, HealthCheck, Soak, soak
from specter_pipeline import testing as c
from specter_pipeline.site_check import check

HEALTH = HealthCheck("https://demo.example.com/health")
EC2 = Ec2(timeout_minutes=60)
SOAKED = DeployStep("app", stacks=["AppStack"], ec2=EC2, soak=Soak([HEALTH], ["demo-api-errors"]))
ARN = "arn:TOKEN:cloudwatch:us-east-1:000000000000:alarm:"


@pytest.fixture(scope="module")
def tpl():
    return asm_build(deploy_step=SOAKED)


def contract(template, deploy_step):
    c.assert_standard_contract(
        template, repo="Specter099/demo", gates=ASM_GATES, assembly=Assembly(),
        deploy_step=deploy_step, post_deploy=[POST],
    )


def test_the_deploy_hands_its_alarms_to_cloudformation(tpl):
    contract(tpl, SOAKED)
    deploy = c.step_commands(tpl, "Deploy-app")[-1]
    without_soak, with_soak = soak.split_either(deploy)
    assert without_soak.endswith("--rollback-trigger-alarm-arns=none --require-approval never")
    assert f"{ARN}demo-site-check" in with_soak and f"{ARN}demo-api-errors" in with_soak
    assert "--monitoring-time-minutes=10" in with_soak


def test_three_bad_minutes_or_silence_set_off_the_alarm(tpl):
    tpl.has_resource_properties("AWS::CloudWatch::Alarm", {
        "AlarmName": "demo-site-check", "MetricName": "Errors", "Period": 60, "Statistic": "Sum",
        "EvaluationPeriods": 3, "Threshold": 1, "TreatMissingData": "breaching",
        "AlarmActions": [Match.any_value()],
    })
    tpl.has_resource_properties("AWS::Events::Rule", {"ScheduleExpression": "rate(1 minute)"})
    tpl.has_resource_properties("AWS::Lambda::EventInvokeConfig", {"MaximumRetryAttempts": 0})
    topic = json.dumps(tpl.find_resources("AWS::SNS::TopicPolicy"))
    assert "AlarmsPublish" in topic


def test_the_deploy_may_read_those_two_alarms_and_nothing_else_new(tpl):
    statements = [
        s for p in tpl.find_resources("AWS::IAM::Policy").values()
        for s in p["Properties"]["PolicyDocument"]["Statement"]
        if s["Action"] == "cloudwatch:DescribeAlarms"
    ]
    assert len(statements) == 1 and len(statements[0]["Resource"]) == 2


def test_without_a_soak_nothing_changes():
    template = asm_build()
    contract(template, DeployStep("app", stacks=["AppStack"]))
    assert "rollback" not in c.step_commands(template, "Deploy-app")[-1]
    template.resource_count_is("AWS::CloudWatch::Alarm", 0)


def test_turning_it_off_makes_cloudformation_forget_the_alarms():
    off = DeployStep("app", stacks=["AppStack"], soak=Soak(minutes=0))
    template = asm_build(deploy_step=off)
    contract(template, off)
    assert "--rollback-trigger-alarm-arns=none" in c.step_commands(template, "Deploy-app")[-1]
    template.resource_count_is("AWS::CloudWatch::Alarm", 0)


def test_the_contract_notices_a_missing_or_undeclared_soak(tpl):
    plain = DeployStep("app", stacks=["AppStack"], ec2=EC2)
    with pytest.raises(AssertionError, match="not declared"):
        contract(tpl, plain)
    with pytest.raises(AssertionError):
        contract(asm_build(deploy_step=plain), SOAKED)
    longer = DeployStep("app", stacks=["AppStack"], ec2=EC2, soak=Soak([HEALTH], ["demo-api-errors"], 20))
    with pytest.raises(AssertionError, match="watches for 10 minutes, not 20"):
        contract(tpl, longer)


class Edited:
    """A template with one deploy command changed."""

    def __init__(self, template, old, new):
        text = json.dumps(template.to_json())
        assert old in text
        self.doc = json.loads(text.replace(old, new))

    def to_json(self):
        return self.doc

    def find_resources(self, kind):
        return {k: v for k, v in self.doc["Resources"].items() if v["Type"] == kind}


@pytest.mark.parametrize("old,new", [
    ("deploy --app /tmp/assembly AppStack --rollback-trigger-alarm-arns=none",
     "deploy --app /tmp/assembly OtherStack --rollback-trigger-alarm-arns=none"),
    ("rm -f /tmp/soak-off", "touch /tmp/soak-off"),
])
def test_the_contract_refuses_an_edited_soak(tpl, old, new):
    with pytest.raises(AssertionError):
        c.assert_builds_once(Edited(tpl, old, new), ASM_GATES)


@pytest.mark.parametrize("make,match", [
    (lambda: Soak(), "something to watch"),
    (lambda: Soak([HEALTH], minutes=4), "5 to 180"),
    (lambda: Soak([HEALTH], minutes=0), "takes no checks"),
    (lambda: Soak([HEALTH] * 5), "at most 4"),
    (lambda: Soak([HEALTH], ["a", "b", "c", "d", "e"]), "at most 5"),
    (lambda: Soak(alarms=["$(id)"]), "alarm names"),
    (lambda: HealthCheck("http://demo.example.com"), "https"),
    (lambda: HealthCheck("https://user:pw@demo.example.com"), "https"),
    (lambda: DeployStep("a", stacks=["S"], soak=Soak([HEALTH])), "timeout_minutes=25"),
    (lambda: DeployStep("a", stacks=["S", "T"], ec2=Ec2(timeout_minutes=30), soak=Soak([HEALTH])),
     "timeout_minutes=35"),
    (lambda: DeployStep("a", ["./deploy.sh"], ec2=EC2, soak=Soak([HEALTH])), "needs stacks"),
    (lambda: DeployStep("a", stacks=["S"], ec2=EC2, soak=Soak([HEALTH]),
                        deploy_environments=[("1" * 12, "us-west-2")]), "deploy_environments"),
    (lambda: DeployStep("a", stacks=["S"], ec2=EC2, soak=Soak([HEALTH]),
                        deploy_args=["--monitoring-time-minutes=1"]), "not deploy_args"),
])
def test_a_soak_that_cannot_work_is_refused(make, match):
    with pytest.raises(ValueError, match=match):
        make()


def test_an_older_cli_is_refused():
    with pytest.raises(ValueError, match="a soak needs CDK CLI"):
        asm_build(deploy_step=SOAKED, cdk_cli_version="2.1100.0")


@pytest.mark.skipif(shutil.which("npx") is None, reason="needs npx")
def test_the_flags_are_the_cli_s_own():
    """--help lists them, so a renamed flag shows up here and not in a deploy."""
    from specter_pipeline.runtimes import DEFAULT_CDK_CLI_VERSION

    run = subprocess.run(
        ["npx", "--yes", f"aws-cdk@{DEFAULT_CDK_CLI_VERSION}", "deploy", "--help"],
        check=False, capture_output=True, text=True, timeout=180,
    )
    if run.returncode != 0:
        pytest.skip("the CDK CLI could not be fetched")
    assert soak.ALARMS_FLAG in run.stdout and soak.MINUTES_FLAG in run.stdout


# --- the shell, run for real -------------------------------------------------------------------


@pytest.mark.parametrize("states,code,deployed", [
    (["OK", "OK"], 0, "with"),
    (["INSUFFICIENT_DATA", "OK"], 0, "with"),
    (["ALARM", "OK"], 0, "without"),
    (["OK", "ALARM"], 0, "without"),
    (["OK", "None"], 1, ""),
    (["OK", "denied"], 1, ""),
])
def test_the_alarms_are_read_before_the_deploy(tmp_path, monkeypatch, states, code, deployed):
    monkeypatch.setattr(soak, "SOAK_OFF_FILE", str(tmp_path / "off"))
    aws = tmp_path / "aws"
    aws.write_text(
        "#!/bin/sh\ncase \"$*\" in\n"
        + "".join(f"  *'--alarm-names {n} '*) S={s} ;;\n" for n, s in zip("ab", states, strict=True))
        + "esac\n[ \"$S\" = denied ] && exit 254\necho $S\n"
    )
    aws.chmod(0o755)
    script = f"{soak.before_deploy_command(['a', 'b'])}\n{soak.either_command('echo RAN=without', 'echo RAN=with')}"
    run = subprocess.run(["sh", "-c", script], check=False, capture_output=True, text=True,
                         env={"PATH": f"{tmp_path}:/usr/bin:/bin"})
    assert run.returncode == code
    assert run.stdout.partition("RAN=")[2].strip() == deployed


def test_a_failed_deploy_fails_the_command():
    assert subprocess.run(["sh", "-c", soak.either_command("false", "false")], check=False).returncode == 1


# --- the check, against a real server ----------------------------------------------------------


@pytest.fixture
def server():
    answers = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            status, body = answers.get(self.path, (404, ""))
            self.send_response(status)
            if status == 302:
                self.send_header("Location", "/ok")
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield answers, f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()


@pytest.mark.parametrize("path,status,contains,ok", [
    ("/ok", 200, "", True), ("/ok", 200, "hello", True), ("/ok", 200, "bye", False),
    ("/broken", 200, "", False), ("/login", 302, "", True), ("/login", 200, "", False),
    ("/gone", 404, "", True),
])
def test_what_counts_as_healthy(server, monkeypatch, path, status, contains, ok):
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    answers, base = server
    answers.update({"/ok": (200, "hello"), "/broken": (500, "oops"), "/login": (302, "")})
    found = check.problem({"url": base + path, "status": status, "contains": contains})
    assert (found is None) is ok, found


def test_a_bad_minute_fails_the_run_and_a_blip_does_not(monkeypatch):
    monkeypatch.setenv("CHECKS", json.dumps([{"url": "https://a", "status": 200, "contains": ""}]))
    monkeypatch.setattr(check.time, "sleep", lambda _: None)
    results = iter(["down", None])
    monkeypatch.setattr(check, "problem", lambda _: next(results))
    check.handler({})
    monkeypatch.setattr(check, "problem", lambda _: "down")
    with pytest.raises(RuntimeError, match="down"):
        check.handler({})


def test_a_url_nobody_answers_is_a_problem(monkeypatch):
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    assert check.problem({"url": "http://127.0.0.1:1/", "status": 200, "contains": ""})


def test_a_token_is_not_a_url():
    with pytest.raises(ValueError, match="https"):
        HealthCheck(cdk.Fn.import_value("url"))
