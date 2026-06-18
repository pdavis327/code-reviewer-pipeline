# Agentic Code Review on OpenShift AI

An autonomous, **in-cluster** code review pipeline. When a pull request is opened
or updated, GitHub calls a webhook on your cluster, an ephemeral
[opencode](https://opencode.ai) agent spins up as a Kubernetes Job, reviews the
diff against an **OpenAI-compatible model running on OpenShift AI**, and posts the
review back onto the PR.

> **The point of the demo:** the agent (and, with an in-cluster model, the model
> too) runs inside your OpenShift cluster. The code being reviewed never has to
> leave the cluster boundary — the differentiator for regulated industries that
> can't use SaaS code-review tools.

## Why this architecture

Instead of hand-building an agent loop with a framework like LangChain, this demo
uses a **prebuilt coding agent (opencode) as the harness** and treats it as a
unit of compute. Your "pipeline" is just the orchestration around it:

```
GitHub PR ──webhook──▶ Route ──▶ Listener (FastAPI) ──creates──▶ Kubernetes Job (Worker)
                                      │                                  │
                                 verifies HMAC                      opencode agent
                                 signature,                         - clones repo
                                 dispatches Job                     - computes diff
                                                                    - asks the model to review
                                                                    - posts the PR comment
                                                                          │
                                                                    OpenShift AI model
                                                                    (OpenAI-compatible)
```

Two things actually run: an always-on **Listener** that receives webhooks and
dispatches work, and a one-per-PR **Worker** Job that does the review and then
disappears. Swapping the harness (opencode → Claude Code, Aider, …) or the model
(any OpenAI-compatible endpoint) doesn't change the orchestration.

## Components

| Component | Path | Role |
|-----------|------|------|
| Listener | `src/main.py` | FastAPI webhook receiver; verifies signatures, dispatches Jobs |
| Orchestrator | `src/orchestrator.py` | Builds an OpenShift-safe (`restricted-v2`) review Job |
| Worker | `src/worker.py` | Clones the PR, runs opencode, publishes the review |
| GitHub utils | `src/github_utils.py` | HMAC verification + idempotent PR comments |
| Helm chart | `chart/` | Deployment, Service, Route, RBAC, ConfigMap, Secret |
| Sample PR | `sample/` | Deliberately buggy fixture for a reliable live demo |
| Scripts | `scripts/` | Helpers (e.g. send a signed test webhook) |

## Design choices that make it production-ish

- **Robust output contract** — the *worker* owns cloning, diffing and posting;
  opencode is only asked to produce review text. The pipeline stays deterministic
  around a non-deterministic core.
- **Read-only agent** — opencode runs with `--agent plan`, so it can read the
  repo for context but never modifies it.
- **OpenShift SCC compliant** — Jobs and the listener run as non-root with an
  arbitrary UID (GID 0), drop all capabilities, no privilege escalation,
  `RuntimeDefault` seccomp.
- **Idempotent reviews** — re-pushing to a PR updates the existing review comment
  rather than spamming new ones.
- **Self-cleaning** — review Jobs set `ttlSecondsAfterFinished` and an
  `activeDeadlineSeconds` timeout.

## Prerequisites

- OpenShift 4.x and the `oc`, `helm`, and `podman` CLIs.
- An **OpenAI-compatible model endpoint** reachable from the cluster — either an
  in-cluster **KServe** model (best for the full data-sovereignty story) or an
  **OpenShift AI MaaS** endpoint. You'll need its URL ending in `/v1`, the model
  id, and an API token if it requires one.
- A container registry you can push to (this guide uses **Quay**).
- A GitHub repo plus a token that can comment on its PRs.

## Deploy

### 1. Build and push the images

```bash
QUAY_USER=<your-quay-username>
podman login quay.io

podman build -t quay.io/$QUAY_USER/code-reviewer-listener:latest -f Dockerfile.listener .
podman build -t quay.io/$QUAY_USER/code-reviewer-worker:latest   -f Dockerfile.worker .

podman push quay.io/$QUAY_USER/code-reviewer-listener:latest
podman push quay.io/$QUAY_USER/code-reviewer-worker:latest
```

Make both Quay repos **public** (simplest), or keep them private and link a pull
secret to the `code-reviewer` service account after install.

### 2. Install with Helm

```bash
WEBHOOK_SECRET=$(openssl rand -hex 20)
echo "Save this webhook secret: $WEBHOOK_SECRET"

helm upgrade --install code-reviewer chart \
  --namespace code-reviewer --create-namespace \
  --set listener.image.repository=quay.io/$QUAY_USER/code-reviewer-listener \
  --set worker.image.repository=quay.io/$QUAY_USER/code-reviewer-worker \
  --set listener.image.tag=latest --set worker.image.tag=latest \
  --set config.llm.baseUrl=<MODEL_URL>/v1 \
  --set config.llm.modelId=<MODEL_ID> \
  --set secrets.llmApiKey=<MODEL_TOKEN_OR_PLACEHOLDER> \
  --set secrets.githubToken=<GITHUB_TOKEN> \
  --set secrets.githubWebhookSecret=$WEBHOOK_SECRET
```

Key values (see `chart/values.yaml` for all):

| Value | Purpose |
|-------|---------|
| `config.llm.baseUrl` | Model endpoint, must end in `/v1` |
| `config.llm.modelId` | Model id as the server expects it |
| `secrets.llmApiKey` | Model API token (placeholder if none needed) |
| `secrets.githubToken` | Token with permission to comment on PRs |
| `secrets.githubWebhookSecret` | Shared secret for webhook HMAC verification |

Confirm the listener is up:

```bash
oc rollout status deploy/code-reviewer-pipeline-listener -n code-reviewer
oc get pods,route -n code-reviewer
```

### 3. Point a live GitHub webhook at the Route

```bash
ROUTE=$(oc get route code-reviewer-pipeline-listener -n code-reviewer -o jsonpath='{.spec.host}')

gh api -X POST repos/<owner>/<repo>/hooks \
  -f name=web \
  -F active=true \
  -f 'events[]=pull_request' \
  -f "config[url]=https://$ROUTE/webhook/github" \
  -f "config[content_type]=json" \
  -f "config[secret]=$WEBHOOK_SECRET" \
  -f "config[insecure_ssl]=0"
```

(You can also add the webhook in the GitHub UI: **Settings → Webhooks → Add
webhook**, payload URL `https://<route>/webhook/github`, content type
`application/json`, the same secret, event **Pull requests**.)

Check that GitHub could reach the cluster:

```bash
gh api repos/<owner>/<repo>/hooks --jq '.[] | {id, last: .last_response}'
```

A `last_response.code` of `200`–`204` means delivery works. If you see a TLS
error (possible on sandbox clusters with a self-signed ingress cert), recreate
the hook with `config[insecure_ssl]=1`.

## Demo workflow

### First-time setup (once per cluster)

Follow the [Deploy](#deploy) steps. Once the listener pod is running and the
GitHub webhook is active, no further setup is needed. The pipeline is
self-managing:

- Finished Jobs **auto-delete** after 1 hour — the namespace stays clean.
- Review comments are **idempotent** — re-running on the same PR updates the
  existing comment rather than adding a new one.
- There is no state to reset between demos.

### Running the demo live

Each time you want to show a fresh review, create a new branch and open a PR.
The webhook fires automatically the moment the PR is opened.

```bash
# 1. Create a new demo branch (increment the suffix each time)
DEMO_BRANCH=demo/review-$(date +%Y%m%d)
git checkout main && git pull origin main
git checkout -b $DEMO_BRANCH

# 2. Add the buggy fixture (the file with planted issues)
mkdir -p services
git show main:sample/payment_service.py > services/checkout.py
git add services/checkout.py
git commit -m "Add checkout service"
git push -u origin $DEMO_BRANCH

# 3. Open the PR — this fires the webhook immediately
gh pr create --fill --base main --head $DEMO_BRANCH \
  --title "Add checkout service"
```

Watch the Job appear on the cluster (takes ~5–10 seconds):

```bash
oc get jobs -n code-reviewer -w
```

Once the Job completes (~60–90 seconds), open the PR in the browser:

```bash
gh pr view $DEMO_BRANCH --web
```

You should see two things on the PR:
- A **summary comment** with Summary / Findings / Verdict
- A **PR review** with inline **"Commit suggestion"** buttons on specific lines

### Show the re-review (the "it updates in place" moment)

Push another commit to the same branch — GitHub fires a `synchronize` event and
the pipeline reviews again, updating the existing comment rather than creating a
new one:

```bash
echo "# updated" >> services/checkout.py
git commit -am "Minor update"
git push
# watch oc get jobs -n code-reviewer -w for a second Job
```

### Narrating the findings

`sample/README.md` has a cheat sheet of the 13 planted issues mapped to file and
line number — use it to walk the audience through what the reviewer caught and
why each finding matters.

### Cleanup after the demo

Branches and PRs are just normal GitHub hygiene — close/delete them whenever:

```bash
gh pr close $DEMO_BRANCH
git push origin --delete $DEMO_BRANCH
git branch -d $DEMO_BRANCH
```

Nothing on the cluster needs cleaning up — Jobs self-delete after an hour.

## Value for Red Hat customers

This demo is less about "AI reviews PRs" (a crowded, mostly-SaaS space) and more
about *how* it does it: a sovereign, self-hosted agentic pattern built on the
Red Hat platform the customer already owns.

### 1. Data sovereignty — the headline

Almost every AI code-review product is SaaS, which means your source code, diffs,
and metadata leave your perimeter. For banks, insurers, healthcare, government,
and defense that is often a non-starter. With an in-cluster model, **the agent
and the model both run inside the customer's OpenShift cluster** — nothing crosses
the boundary. This is the single most compelling reason a regulated enterprise
picks this over a GitHub/SaaS reviewer.

### 2. Builds on what they already bought

No new vendor, no new control plane. The demo reuses existing Red Hat investments:

- **OpenShift AI** serves the model (any OpenAI-compatible LLM, e.g. vLLM on KServe).
- **Helm** deploys the pipeline as a standard workload.
- **OpenShift registry/RBAC and the `restricted-v2` SCC** secure it.
- **Kubernetes Jobs** are the execution substrate — ephemeral, isolated, scale-to-zero.

The AI capability becomes a workload on the platform, not another silo to govern.

### 3. Predictable cost, no per-seat tax

SaaS reviewers charge per seat or per repo, indefinitely. This runs on existing
cluster capacity, spins up **one ephemeral Job per PR revision**, and scales to
zero between reviews. Customers reuse the same GPUs that serve their other
OpenShift AI workloads.

### 4. No lock-in — bring your own harness and model

The orchestration is independent of both the agent and the model. Swap opencode
for another harness, or point `config.llm.baseUrl` at a different model, without
touching the pipeline. Customers keep control of their AI supply chain.

### 5. A reusable pattern, not a point solution

Code review is the demo, but the real asset is the **"agent-as-an-ephemeral-Job"
blueprint**. The same shape powers other agentic pipelines the customer will want
next: test generation, documentation, dependency upgrades, IaC review, or
legacy-code migration — all in-cluster, all governed the same way.

### 6. Security posture that survives an audit

Read-only review agent, non-root under `restricted-v2`, all capabilities dropped,
HMAC-verified webhooks, and secrets that never leave the cluster.

### Who it's for

Regulated and IP-sensitive organizations — financial services, healthcare,
public sector, defense, and any enterprise that wants the productivity of agentic
dev tooling without sending code to a third party.

### Honest caveats worth raising proactively

- **Egress for provider adapters**: opencode fetches its OpenAI-compatible
  adapter at runtime. For air-gapped clusters, pre-bake or mirror it.
- **Model quality vs. size**: smaller models miss some findings; a larger model
  behind the same endpoint improves recall without changing the pipeline.
- **Non-determinism & auditability**: agent reviews vary run to run; pair with
  logging/evals if the customer needs reproducibility.

## Security

- Webhook payloads are HMAC-verified (`X-Hub-Signature-256`).
- Secrets are mounted from a Kubernetes `Secret` (use External/Sealed Secrets in
  production; set `secrets.createSecret=false`).
- The review agent is read-only and runs under the `restricted-v2` SCC.
