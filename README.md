# Agentic Code Review on OpenShift AI

An autonomous, **in-cluster** code review pipeline. When a pull request is opened
or updated, an ephemeral [opencode](https://opencode.ai) agent spins up as a
Kubernetes Job, reviews the diff against a **self-hosted model served by
OpenShift AI (KServe)**, and posts the review back to the PR.

> **The point of the demo:** the agent *and* the model run entirely inside your
> OpenShift cluster. No source code, diffs, or metadata ever leave the cluster
> boundary — the differentiator for regulated industries that can't use SaaS
> code-review tools.

## Why this architecture

Instead of hand-building an agent loop with a framework like LangChain, this demo
uses a **prebuilt coding agent (opencode) as the harness** and treats it as a
unit of compute. Your "pipeline" is just the orchestration around it:

```
GitHub PR  ──webhook──▶  Listener (FastAPI)  ──creates──▶  Kubernetes Job
                              │                                  │
                         verifies HMAC                      opencode agent
                         signature                          - clones repo
                                                            - computes diff
                                                            - reviews via KServe model
                                                            - posts PR comment
                                                                  │
                                                            OpenShift AI / KServe
                                                            (vLLM, OpenAI-compatible)
```

Swapping the harness (opencode → Claude Code, Aider, etc.) or the model
(any OpenAI-compatible KServe endpoint) doesn't change the orchestration.

## Components

| Component | Path | Role |
|-----------|------|------|
| Listener | `src/main.py` | FastAPI webhook receiver; verifies signatures, dispatches Jobs |
| Orchestrator | `src/orchestrator.py` | Builds an OpenShift-safe (`restricted-v2`) review Job |
| Worker | `src/worker.py` | Clones the PR, runs opencode, publishes the review |
| GitHub utils | `src/github_utils.py` | HMAC verification + idempotent PR comments |
| Helm chart | `chart/` | Deployment, Service, Route, RBAC, ConfigMap, Secret |
| GitOps | `deploy/argocd-app.yaml` | ArgoCD Application for the chart |
| Sample PR | `sample/` | Deliberately buggy fixture for a reliable live demo |
| Scripts | `scripts/` | Build a local sample PR; send a signed test webhook |

## Design choices that make it production-ish

- **Robust output contract** — the *worker* owns cloning, diffing and posting;
  opencode is only asked to produce review text. The pipeline stays deterministic
  around a non-deterministic core, instead of hoping the agent writes a file to
  an exact path.
- **Read-only agent** — opencode runs with `--agent plan`, so it can read the
  repo for context but never modifies it.
- **OpenShift SCC compliant** — Jobs and the listener run as non-root with an
  arbitrary UID (GID 0), drop all capabilities, no privilege escalation,
  `RuntimeDefault` seccomp.
- **Idempotent reviews** — re-pushing to a PR updates the existing review comment
  rather than spamming new ones.
- **Self-cleaning** — review Jobs set `ttlSecondsAfterFinished` and an
  `activeDeadlineSeconds` timeout.
- **Offline demo mode** — with no GitHub token configured, the worker prints the
  review to the Job logs, so you can demo without touching GitHub.

## Prerequisites

- OpenShift 4.x with **OpenShift AI** and a **KServe-served, OpenAI-compatible
  model** (e.g. vLLM). Note its in-cluster URL ending in `/v1`.
- `oc`, `helm`, and `docker`/`podman`.
- (Optional) OpenShift GitOps (ArgoCD) for the GitOps flow.
- (Optional) A GitHub repo + token to post real PR comments.

## Quick start

### 1. Build and push images

```bash
make images push REGISTRY=quay.io/your-org TAG=v1
```

### 2. Deploy with Helm

```bash
helm upgrade --install code-reviewer chart \
  --namespace code-reviewer --create-namespace \
  --set listener.image.repository=quay.io/your-org/code-reviewer-listener \
  --set worker.image.repository=quay.io/your-org/code-reviewer-worker \
  --set listener.image.tag=v1 --set worker.image.tag=v1 \
  --set config.llm.baseUrl=http://my-model-predictor.code-reviewer.svc.cluster.local:8080/v1 \
  --set config.llm.modelId=your-model-id \
  --set secrets.githubToken=ghp_xxx \
  --set secrets.githubWebhookSecret=$(openssl rand -hex 20)
```

Key values (see `chart/values.yaml` for all):

| Value | Purpose |
|-------|---------|
| `config.llm.baseUrl` | KServe model endpoint, must end in `/v1` |
| `config.llm.modelId` | Model id as the server expects it |
| `secrets.githubToken` | Token with permission to comment on PRs |
| `secrets.githubWebhookSecret` | Shared secret for webhook HMAC verification |
| `secrets.llmApiKey` | Placeholder if the model needs no auth |
| `route.enabled` | Expose the listener via an OpenShift Route |

### 3. Wire up the GitHub webhook

```bash
oc get route code-reviewer-pipeline-listener -o jsonpath='{.spec.host}'
```

In your repo: **Settings → Webhooks → Add webhook**
- Payload URL: `https://<route-host>/webhook/github`
- Content type: `application/json`
- Secret: the value you set for `secrets.githubWebhookSecret`
- Events: **Pull requests**

Open or update a PR and watch the review appear as a comment.

## GitOps (ArgoCD) deployment

Edit `deploy/argocd-app.yaml` to point at your fork, then:

```bash
oc apply -f deploy/argocd-app.yaml
```

## Demoing without GitHub

### Built-in buggy sample

The repo ships with a deliberately buggy "PR" (`sample/payment_service.py`) that
has issues planted across every severity, so the review always lands well in
front of an audience. Build a local sample repo:

```bash
./scripts/create-sample-pr.sh
# prints REPO_URL=file:///tmp/sample-pr-repo and BASE_SHA / HEAD_SHA
```

Run the worker directly against it (needs opencode + a reachable model):

```bash
REPO_URL=file:///tmp/sample-pr-repo \
BASE_SHA=<base> HEAD_SHA=<head> \
LLM_BASE_URL=http://<model>:8000/v1 LLM_MODEL_ID=your-model \
python -m src.worker
```

With no `GITHUB_TOKEN` set, the worker prints the review to stdout (demo mode).
See `sample/README.md` for the cheat sheet of planted issues to narrate against.

### Through the listener

Run the listener locally against your cluster and fire a signed webhook:

```bash
# Terminal 1 — listener using your kubeconfig
make run-local WORKER_IMAGE=quay.io/your-org/code-reviewer-worker:v1

# Terminal 2 — simulate a PR event (paste the sample SHAs into the payload first)
WEBHOOK_URL=http://localhost:8080/webhook/github \
WEBHOOK_SECRET=mysecret \
./scripts/test-webhook.sh
```

Then follow the Job:

```bash
oc get jobs -l app=opencode-worker -w
oc logs -f job/<job-name>
```

## Value for Red Hat customers

This demo is less about "AI reviews PRs" (a crowded, mostly-SaaS space) and more
about *how* it does it: a sovereign, self-hosted agentic pattern built entirely
on the Red Hat platform the customer already owns.

### 1. Data sovereignty — the headline

Almost every AI code-review product is SaaS, which means your source code, diffs,
and metadata leave your perimeter. For banks, insurers, healthcare, government,
and defense that is often a non-starter. Here, **the agent and the model both run
inside the customer's OpenShift cluster** — nothing crosses the boundary. This is
the single most compelling reason a regulated enterprise picks this over a
GitHub/SaaS reviewer.

### 2. Builds on what they already bought

No new vendor, no new control plane. The demo reuses the customer's existing
Red Hat investments:

- **OpenShift AI + KServe** serve the model (any OpenAI-compatible LLM, e.g. vLLM).
- **OpenShift GitOps (ArgoCD)** deploys and continuously reconciles the pipeline.
- **OpenShift internal registry, RBAC, and the `restricted-v2` SCC** secure it.
- **Kubernetes Jobs** are the execution substrate — ephemeral, isolated, scale-to-zero.

The AI capability becomes a workload on the platform, not another silo to govern.

### 3. Predictable cost, no per-seat tax

SaaS reviewers charge per seat or per repo, indefinitely. This runs on existing
cluster capacity, spins up **one ephemeral Job per PR revision**, and scales to
zero between reviews. Customers reuse the same GPUs that serve their other
OpenShift AI workloads.

### 4. No lock-in — bring your own harness and model

The orchestration is independent of both the agent and the model. Swap opencode
for another harness, or point `config.llm.baseUrl` at a different KServe model,
without touching the pipeline. Customers keep control of their AI supply chain.

### 5. A reusable pattern, not a point solution

Code review is the demo, but the real asset is the **"agent-as-an-ephemeral-Job"
blueprint**. The same shape powers other agentic pipelines the customer will want
next: automated test generation, documentation, dependency upgrades, IaC review,
or legacy-code migration — all in-cluster, all governed the same way.

### 6. Security posture that survives an audit

Read-only review agent, non-root under `restricted-v2`, all capabilities dropped,
HMAC-verified webhooks, and secrets that never leave the cluster. It demos *and*
defends well in front of a security team.

### Who it's for

Regulated and IP-sensitive organizations — financial services, healthcare,
public sector, defense, and any enterprise that wants the productivity of agentic
dev tooling without sending code to a third party.

### Honest caveats worth raising proactively

- **Egress for provider adapters**: opencode fetches its OpenAI-compatible
  adapter at runtime. For air-gapped clusters, pre-bake or mirror it.
- **Non-determinism & auditability**: agent reviews vary run to run; pair with
  logging/evals if the customer needs reproducibility.
- **Supportability**: opencode is OSS and young — great for the self-hosted
  story, but discuss the support model for production.

## Security

- Webhook payloads are HMAC-verified (`X-Hub-Signature-256`).
- Secrets are mounted from a Kubernetes `Secret` (use External/Sealed Secrets in
  production; set `secrets.createSecret=false`).
- The review agent is read-only and runs under the `restricted-v2` SCC.
