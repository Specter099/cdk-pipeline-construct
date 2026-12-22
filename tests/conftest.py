"""Settings for every test."""

import json
import os

# CDK's own rules catch values that synthesize but fail at deploy, such as a project name CodeBuild
# refuses. They are warnings by default, which a test run prints and passes; here they are errors.
# The jsii process reads this when it starts, so it is set before any test imports aws_cdk.
os.environ["CDK_CONTEXT_JSON"] = json.dumps({"@aws-cdk/core:validateAgainstDefaultRules": True})
