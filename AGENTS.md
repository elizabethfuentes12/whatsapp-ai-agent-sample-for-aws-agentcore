# AGENTS.md

Sample: one Strands Agents multimodal agent on Amazon Bedrock AgentCore Runtime (with AgentCore Memory) behind WhatsApp and Instagram. Three independent Python CDK apps (CDK 2.279, aws-cdk CLI 2.1150.0, strands-agents 1.69, bedrock-agentcore 1.30). Python 3.13 on arm64 for the runtime and Lambdas. Demo code, not a production reference. Each stack folder has its own `AGENTS.md`.

## Commands

All of this works offline with fake credentials; nothing needs a real AWS account until deploy.

```bash
# Per stack, from its folder (00-agent-agentcore, 01-whatsapp-end-user-messaging, 02-multichannel-api-gateway)
uv venv .venv --python 3.13 && source .venv/bin/activate
uv pip install -r requirements-dev.txt     # stack 00 also needs the runtime packages: see its AGENTS.md
python -m pytest -q                        # must pass

export AWS_ACCESS_KEY_ID=x AWS_SECRET_ACCESS_KEY=x CDK_DEFAULT_REGION=us-east-1
npx --yes aws-cdk@2.1150.0 synth --quiet   # must pass
npx --yes aws-cdk@2.1150.0 deploy         # needs a real account and approval; context options (-c key=value) are in each stack README

# Repository root
python scripts/check_repo.py               # must pass: placeholders, TRK links, em dashes, retired model id, README sections, notebook outputs
```

Stacks 00 and 02 need `uv` and network on first synth (the zip and the arm64 layer are built then). Deploy order: 00, then 01 or 02.

## Gotchas

- Stacks share configuration only through SSM. Stack 00 writes `/agentcore/agent_runtime_arn`, `s3_bucket_name`, `memory_id`, `runtime_role_arn`; stack 02 writes `/agentcore/unified_users_table_name`. Stacks 01 and 02 read them at deploy time via `StringParameter.value_for_string_parameter`, so synth needs no credentials. Never add synth-time boto3 calls; never rename these parameters.
- Default model `global.anthropic.claude-sonnet-4-6` is defined in `00-agent-agentcore/agentcore/config.py` and mirrored in `multimodal_agent.py`; a test keeps them equal. `check_repo.py` fails if the retired Sonnet 4 id (`us.anthropic.claude-sonnet-4-20250514-v1:0`) returns.
- Video model `global.twelvelabs.pegasus-1-5-v1:0` (`DEFAULT_VIDEO_MODEL_ID`, same file) is cross-Region inference only and needs the S3 bucket in the request Region. It has its own IAM statement.
- Build the agent per request, inside a `with` block, with its own session manager. A runtime microVM serves several sessions and Strands raises `ConcurrencyException` on overlapping calls. Never add a module-global agent (the model client may be shared).
- Memory ids: `actor_id` (user) and `session_id` (conversation) are each padded with `ljust(33, "0")`. Stack 02 actor ids come from the unified users table; stack 01 uses `wa-user-<phone>`.
- Stack 02 also sends the actor id in header `X-Amzn-Bedrock-AgentCore-Runtime-Custom-Actor-Id` through a boto3 `before-sign` hook, because `InvokeAgentRuntime` has no parameter for custom headers.
- Memory namespaces (`/facts/{actorId}/`, `/preferences/{actorId}/`, `/summaries/{actorId}/{sessionId}/`, `/episodes/{actorId}/`) are declared in CDK and read by the agent: change `config.py` and `agent_helpers.py` together.
- AgentCore Memory stores only text. The text block must be the first content block (the session manager reads `content[0]["text"]`). Validate media before it reaches the agent: bad content cannot be removed per record, the memory resource would have to be recreated. Decoded media is capped at about 1.5 MB.
- `link_account` (stack 02) uses only the verified `user_id` from the payload, never a model argument, and refuses merges unless `LINK_ALLOW_MERGE=true`.
- Every prompt starts with trusted tags (`[Channel: ...]`, in stack 02 also `[UserID: ...]`, `[User: ...]`). Keep `message_utils.neutralize_tags` on any new path that puts user text or profile names in a prompt.
- Buffering: stacks 01 and 02 use a DynamoDB Stream tumbling window (`buffer_seconds` of the Lambda construct) keyed by `from_phone` + `id` so one sender stays in one shard.
- Runtime: the agent file must end with `app.run()`; do not exclude packages from the zip; do not put `bedrock-agentcore-starter-toolkit` in runtime requirements (it is a CLI). After redeploying agent code, a running session keeps the old code until it idles out (15 min) or you use a new `session_id`.
- Stack 02 webhook is public on purpose (Meta calls it); the gate is `X-Hub-Signature-256` HMAC over the raw body, fail closed, no bypass flag, no CORS. Stack 01 has no public endpoint.
- Runtime network mode is PUBLIC with SigV4 on purpose. Gateway, Identity, Policy and Evaluations are documented as next steps, not deployed.
- IAM avoids `Resource: "*"` except X-Ray write and `cloudwatch:PutMetricData`, which cannot be scoped. Inference profiles need the foundation model ARN with a Region wildcard.
- Secret values that start with `CHANGE_ME` count as unconfigured.
- Generated or ignored, never commit: `.venv`, `cdk.out`, `agent_files/deployment_package*`, `layers/.build*`, `*_executed.ipynb`. Notebooks are committed without outputs.
- Do not rewrite git history to shrink the repo.

## Conventions

- Docs: no em dashes, no TL;DR section, TRK parameters on links to aws.amazon.com, docs.aws.amazon.com, community.aws, builder.aws.com, strandsagents.com and kiro.dev (the exact parameter is in `scripts/check_repo.py`), README sections Contributing, Security and License, inclusive language (allowlist, denylist, primary, replica). `check_repo.py` enforces the mechanical ones.
- Do not tell users to run `jupyter notebook <path>`; say to open the notebook in JupyterLab or VS Code.
- Logs hold ids, counts and exception types only: never message text, phone numbers (use `mask_phone`), tokens or provider error bodies. Tokens are never stored in DynamoDB or put in URLs.
- Demo GIFs and the architecture diagram live once in root `images/`; stack READMEs link to `../images/`. Only media unique to a stack goes in its own `images/`.

## Boundaries

- Always: run the pytest, synth and `check_repo.py` commands above before finishing; update the stack `AGENTS.md` when you change a command or gotcha.
- Ask first: adding or bumping a dependency pin, changing the SSM contract or memory namespaces, changing IAM, deploying.
- Never: commit secrets, tokens, account IDs or notebook outputs; hand-edit generated files; log message content; bypass the webhook signature check.
