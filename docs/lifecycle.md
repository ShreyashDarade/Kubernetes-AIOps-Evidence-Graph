# Alert-to-deploy lifecycle

Takes a production alert, finds the cause in the logs and the code, writes a fix, proves it on a
running server, and carries it through pull request, build and deployment.

```mermaid
flowchart LR
    A[Alert webhook] --> B[Collect logs]
    B --> C[Diagnose]
    C --> D{Fails on a<br>live server?}
    D -- no --> C
    D -- yes --> E[Fix]
    E --> F{Rules and live<br>server pass?}
    F -- no --> E
    F -- yes --> G{AI review}
    G -- rejected --> E
    G -- approved --> H[Push and open PR]
    H --> I{Build}
    I -- failed --> E
    I -- passed --> J[/Approve merge/]
    J --> K[Merge and build release]
    K --> L[/Approve deploy/]
    L --> M[Deploy and check live]
    M -- failed --> N[Roll back]
```

## Providers

Any row works with any other, so GitHub can build on Actions, Jenkins or CircleCI, for example.

| Stage | Choices |
| --- | --- |
| Logs and alerts | `signoz`, `loki`, `elasticsearch` (and OpenSearch), `datadog`, `sentry` |
| Code | `github`, `gitlab`, `bitbucket`, `azure_repos`, `gitea` (and Forgejo) |
| Build | `github_actions`, `jenkins`, `gitlab_ci`, `azure_pipelines`, `circleci` |
| Deploy | `kubernetes`, `argocd`, `flux`, `helm`, `ecs` |
| Model | Any LangChain chat model, as `provider:model`, with fallbacks |

GitLab CI can only build code hosted elsewhere through a pull mirror, which is a paid GitLab feature.

## Set up

1. `pip install -e ".[lifecycle]"`
2. Copy `config/lifecycle.example.yaml` to `config/lifecycle.yaml` and choose providers.
3. Set the variables that file refers to, including `LIFECYCLE_API_TOKEN`.
4. `uvicorn src.lifecycle.app:app --port 8600`. It checks every provider and skill, and refuses to
   start if one is misconfigured.
5. Point your alerts at `POST /api/v1/lifecycle/webhooks/<project>`. SigNoz, Loki, Elasticsearch and
   Datadog send `Authorization: Bearer <webhook_secret>`. Sentry signs with its client secret.
   Datadog and Elasticsearch need a payload template, given at the top of their adapters.

## API

Send `Authorization: Bearer <api_token>` to everything except webhooks and `/health`.

| Request | Purpose |
| --- | --- |
| `POST /api/v1/lifecycle/runs` | Start a run by hand: `{"project", "title", "description"}` |
| `GET /api/v1/lifecycle/runs`, `/runs/{id}` | List runs, or see one with its evidence and events |
| `POST /runs/{id}/decision` | `{"approved", "subject", "by"}`. `subject` is the exact commit or image shown in `pending_approval` |
| `POST /runs/{id}/retry` | Continue from the step that failed |
| `POST /runs/{id}/abandon` | Give up, so the project can start another run |
| `GET /providers`, `/skills` | What is installed |

## Extending it

**New knowledge: add a Markdown file.** Create `skills/<stage>/<name>/SKILL.md` and restart. See
[skills/README.md](../skills/README.md). Each skill under `skills/review/` is one more check a fix must pass.

**New provider: add one module** in `src/lifecycle/providers/<stage>/` with a class marked
`@register("<stage>")` that implements the interface in `src/lifecycle/contracts.py`. It is found
automatically. A Markdown file cannot do this, because it needs code and credentials.

## Design decisions

| Decision | Why |
| --- | --- |
| LangGraph runs the steps; agents only think | Order, limits and approvals are ordinary code, so a model cannot skip them |
| A run is saved after every step | It survives restarts and can wait days for an approval |
| Agents get no commands, network or credentials | Logs and source files can contain text planted to steer a model |
| Git metadata is kept outside the agent's folder | An edited hook or remote could otherwise run code or leak the token |
| The probe is fixed before any edit, and code judges it | The author of a fix cannot weaken its own test |
| The failure must be reproduced first | Otherwise a passing check proves nothing |
| The reviewer sees the change but not the author's reasoning | It has to reach its own conclusion |
| Approval names an exact commit or image | It cannot carry over to something else |
| One active run per project | Two fixes never deploy at the same time |
| The previous release is recorded before deploying | A failed rollout or live check restores it without asking |

## Limits

- **The live check is not sandboxed.** The service runs as an ordinary process, so it stays off until
  `run.allow_unsandboxed` is set. Use a disposable machine or container.
- The probe is one HTTP request to a freshly started service. Bugs that need existing data, several
  requests or load are reported as `not_reproduced`.
- Only `GET` probes are repeated on the deployed service, so production data is never changed.
- Argo CD with auto-sync, and Flux, follow git. A failed release there opens a revert pull request
  that a person must merge.
- Run one instance of the service. The lease covers projects, but restart recovery assumes a single instance.
- Postgres storage needs Linux or macOS. On Windows, use the SQLite default.
