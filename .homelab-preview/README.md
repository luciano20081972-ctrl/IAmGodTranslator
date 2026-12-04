# IAGT private preview delivery integration

Control Protocol v1 applies. This integration is based on IAGT PR #18
at `446d1631f7af9a400aba005f633c53da153349bf` and the
[Homelab PR #13 preview contract](https://github.com/luciano20081972-ctrl/homelab-ops/blob/a6ff53395cd04950431c594b7b5619e68a4a166c/docs/private-preview-delivery.md).
The IAGT Dockerfile and application adapter are copied byte for byte.
The smoke script adds IAGT isolation assertions and prints the image
archive hash. The workflow binds the original Homelab publisher to
IAGT plus the existing website and Desktop gates.

## Review evidence

The draft workflow checks out the exact reviewed source, builds the
Linux amd64 image using the digest-pinned Python base and hashed
Linux CPython 3.12 dependencies, then runs a disposable web container.
The container uses a read-only root, a bounded temporary filesystem
and network mode `none`. The smoke test checks the website, readiness,
a seeded synthetic novel and its disposable SQLite database. It
checks loopback is the only network interface, no port is published,
no host bind or secret mount is present, production credential
environment variables are absent, and translation autostart and
external authentication are disabled. Real credentials, PostgreSQL
connections and paid translation are outside the preview. Production
and Desktop code is unchanged. The reused A2 and Desktop workflows
run the existing cases for website, translation and Desktop delivery.

The build records source commit, tree, local image ID and the SHA-256
of its loaded-image archive. These are eligibility evidence. An OCI
manifest digest and a signed provenance bundle become available only
after an approved publication. Draft builds skip the preview image
artifact upload and Publisher job. The existing Desktop and A2
qualification evidence retains its prior artifact behavior.

## Prepare protected branch settings after approval

1. Create an owner-reviewed ruleset scoped to the exact branch
   `preview-homelab`. Require pull requests and approvals, including
   review of changes to `.github/workflows/` and `.homelab-preview/`.
   Require the observed successful preview build, A2 aggregate gate,
   and both existing Desktop checks. Review the exact Actions check
   context names in this draft. Block force push and deletion, discard
   stale approvals, and prevent bypass. Do not seed or admit changes
   until the owner approves both the ruleset and the initial source.
2. Configure `homelab-preview-publication` as a protected GitHub Actions
   environment for the exact branch, with a required owner reviewer
   and self-review/bypass disabled where the repository plan supports
   those controls. Keep `HOMELAB_PREVIEW_PUBLICATION_ENABLED` unset until
   publication is separately approved. If the necessary protections
   are unavailable, leave publishing disabled.
3. In a separate publication approval, identify the exact reviewed
   source, the package
   `ghcr.io/luciano20081972-ctrl/iagt-homelab-preview`, and the requested
   public visibility for synthetic preview bytes. Only then set the
   repository variable to `true` and admit an approved protected-branch
   update. Check the exact resulting push SHA and confirm its preview,
   A2 and Desktop gates succeeded before approving the paused
   publication job. An existing disabled push may be rerun in full
   only if GitHub evaluates the newly approved setting for that
   exact run. Otherwise use a new reviewed branch update.
4. Record the run ID, source SHA, tree, local image/archive evidence
   and OCI manifest digest. Verify the public package/attestation
   through the [Homelab admission procedure](https://github.com/luciano20081972-ctrl/homelab-ops/blob/a6ff53395cd04950431c594b7b5619e68a4a166c/docs/private-preview-delivery.md#pipeline-and-artifact-admission).
   The exact signer is this repository's
   `.github/workflows/homelab-preview.yml` at the published commit on
   `refs/heads/preview-homelab`, on a GitHub-hosted runner. Treat the
   `sha-<commit>` tag as a locator and use `image@sha256:…` as the
   immutable identity. Missing or invalid provenance blocks retrieval.

Publishing uses the GitHub-hosted short-lived token only in the separate
publisher job. That job reloads and checks the tested image archive
and does not run application code. No credential or inbound connection
to Ubuntu is needed. The preview entry point accepts the protected
host-created Unix socket descriptor expected by the Homelab runner.
Actual installation, private routing and recovery remain separate
owner approvals. If the preview publication scope is withdrawn, disable
the enablement variable and preserve prior digest evidence. No production
promotion, database change or public application route follows from
this review or from package publication.
