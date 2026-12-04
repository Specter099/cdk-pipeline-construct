# Pipeline console

A phone-friendly web page over CodePipeline. It shows what is waiting for approval, **which commit**
each approval is for, whether a newer commit is waiting behind it, what is live, and each
pipeline's stages and history, with a link to every commit's PR.

This is the **read-only** milestone. Approving still happens in the AWS console; the page links
there. It is not part of the `specter-pipeline` package: installing the construct does not pull it in.

```
web/      static page (plain HTML, CSS, JavaScript; no build step)
lambda/   read API: CodePipeline responses -> what the page shows
stack.py  S3 + CloudFront + HTTP API + Lambda, signing in through an existing Cognito user pool
```

## Deploy

Every parameter lives in `console/settings.toml`. It is git-ignored, because this repository is
public; [`settings.example.toml`](settings.example.toml) is the template and describes each one.
From the repository root, with credentials for the account whose pipelines you want to see:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt -c constraints-dev.txt
cp console/settings.example.toml console/settings.toml   # then fill it in
cdk -a "python3 console/app.py" deploy
```

Use `-c settings=<path>` to read another file. Leave the three domain settings empty to use the
CloudFront address. The pool must use managed login with MFA. The stack adds an app client, its
login style and the approvers group to the pool and changes nothing else.

Then add yourself to the group, which the stack deliberately does not do:

```bash
aws cognito-idp admin-add-user-to-group --user-pool-id <pool id> --username <you> --group-name approvers
```

A valid sign-in alone is not enough: the API also requires the group, because the pool is shared.
