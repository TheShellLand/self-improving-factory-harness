# Browser operator console

Run `PYTHONPATH=. python -m scripts.run_host` on the Docker host after installing
`requirements.txt`, building both images with `bash build.sh` and
`bash scripts/build_agent.sh`, and configuring the environment below. This entry
point combines the HTTPS API and one fenced scheduler. `scripts.main` remains the
API-only entry point; it does not start model work. The API image serves the same
console but does not contain Docker or start a sibling-container worker.

Required configuration:

- `SIFH_DB_PATH`: durable SQLite vault path; `SIFH_REPO_PATH`: clean managed Git
  checkout; `SIFH_HOST_ID`: stable identity for this Docker host.
- `SIFH_OPERATOR_CREDENTIALS`: expiring bearer records described in
  [operator authorization](operator_authorization.md). Tokens come from the
  environment and are entered into the browser password field. Identity comes
  from the authenticated record, never the form.
- `SIFH_TLS_CERT_FILE`, `SIFH_TLS_KEY_FILE`: readable server certificate and key.
  Explicit `SIFH_OPERATOR_ALLOW_HTTP=true` is supported only with a loopback
  listener for local development. The default refuses missing TLS.
- `SIFH_PROVIDER`, `SIFH_MODEL`, `SIFH_MODEL_BASE_URL`, and
  `SIFH_MODEL_CREDENTIAL_NAME`: explicit pi provider settings. The named variable
  contains the exact credential; only that model credential is forwarded to the
  child. Operator tokens and host pi auth files are not copied.
- `SIFH_CHECK_COMMANDS`: JSON arrays of explicit check argv, defaulting to
  `[["python","-m","unittest","discover","-s","tests","-q"]]`;
  `SIFH_CHECK_IMAGE` defaults to `sifh_runtime`.

Optional `SIFH_GOAL_POLICIES` is a host-owned JSON registry. For example,
`{"answer-42":{"kind":"text","expected":"42","max_iterations":3,"timeout":240}}`
requires the final summary to equal `42`. Source policies use `kind: "source"`
and `source_files: ["relative/path.py"]`; completion requires isolated checks and
the linked applied commit. The operator selects a policy or writes
`/goal answer-42 request text`. Policy content and its hash are frozen at admission;
changing the registry refuses old queued goals. Model claims cannot select their
own verifier. Bounds, rejection, and deadline expiry remain terminal outcomes;
they never become verified completion.

Open the configured HTTPS origin, connect with an operator token, submit work,
and inspect the task. Add queued context, vote its priority, and choose **Select
next** explicitly. Fresh scheduling is paused. **Resume** processes eligible
issues sequentially. **Pause** stops new admission. **Stop worker** allows the
configured grace and then cancels; interrupted attempts remain RUNNING until
**Recover stopped attempt** proves actual parent/child termination. **Retry task**
creates eligibility for a new attempt while retaining the old one. Uncertain
children and unresolved Git work continue to block admission.

The console displays retained goal iterations, live event previews, paged audit
history, exact proposed replacements as bounded diffs, isolated check results,
cleanup evidence, and resulting commit hashes. Older records without retained
replacement text are labeled accordingly. Conversations freeze at claim time;
submit a follow-up task for later instructions. All browser mutations also
enforce their permissions through direct API requests. Tokens live only in tab
memory and are cleared on disconnect; untrusted content is rendered as text.

Reflection is enabled by default and proposes inactive snapshot updates.
`SIFH_REFLECTION_ENABLED=false` explicitly disables analysis for bounded demos.
`SIFH_STRATEGY_BASELINE` defaults to `{}`. A legacy vault requires an explicitly
reviewed `SIFH_LEGACY_STRATEGY_UPDATE_ID` watermark before snapshot initialization.
`SIFH_EVALUATION_DIRECTORY` optionally imports a verified complete comparison for
diagnostic display, including regressions. Import grants no activation authority.

Reproduce the live browser check with installed Chrome and Selenium:

```sh
PYTHONPATH=. python -m scripts.check_browser /tmp/new-browser-evidence --evaluation /path/to/comparison
```

The helper uses a new private browser profile, disposable repository/vault,
fixture HTTPS certificate and expiring environment credentials. Its Chrome alone
explicitly accepts that self-signed certificate. After setup, submissions,
selection, pause/resume, source inspection, interruption, recovery and retry all
go through browser controls. It retains screenshots, source hashes, audit state,
and real child identities. The configured local model endpoint must be reachable;
failures remain separate evidence directories rather than being hidden.
