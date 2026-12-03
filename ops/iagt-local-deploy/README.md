# IAGT local-library rollout preparation

This checkpoint runs the application image from PR #13 at `60d4c3dc0f6ef720107b2c2c0dbe79c034291197`, qualified by [47043326798](https://github.com/luciano20081972-ctrl/IAmGodTranslator/actions/runs/47043326798). It adapts the existing Windows Homelab package and leaves native account authentication to a separate checkpoint.

The warm service can answer the public health route while its admin login returns `503 admin_password_not_configured`. Both the password and signing files must reach the **serving** process. A different primary container's configuration cannot repair the serving instance. Existing Supabase account settings and user IDs remain in place. A content-matching local mirror does not fix the owner's Supabase login.

## Preparation from Windows

With PowerShell 7.2+, curl.exe, and the established trusted SSH identity, run the one read-only preflight. With no plan, it inventories the specific application and prompts for the existing tailnet URL. With the local plan, it verifies Ubuntu identity, private ingress, PostgreSQL, image and both Compose revisions. It prints the computed hashes on a mismatch so the operator can compare them to the approved configuration.

    pwsh -NoProfile -File .\Invoke-ApplicationGoLive.ps1 -Action Check -SshTarget $Target -Plan $Plan

Copy the example plan into the existing protected local operator directory. Review its fields against the existing capture/restore record and live inventory. Use the existing protected backup procedure in [Homelab PR #10](https://github.com/luciano20081972-ctrl/homelab-ops/tree/05caf716f8e87289a8929094767bcc87ed8454f3). The rollout candidate overlays the **existing** Compose file and interpolation environment. Set `IAGT_WARM_SCHEMA` even if applying only `app`, because Compose resolves both services. Set the serving service's schema explicitly to the verified local library schema. Record the qualified image ID and the PostgreSQL cluster, database, schema, port and routing alias. Use `homelab_admin` over the existing PostgreSQL container's local authentication. If required, set the path to an **already mounted** admin password file inside that PostgreSQL container. The Unix execution user remains `postgres`; the database login is `homelab_admin`. Application authentication uses the existing protected database URL file for the existing application role.

Review the command, existing listener, proxy trust, existing Supabase Auth configuration, and file readability as the application process user. Existing volumes and networks stay with the base Compose definitions. Pin which service Caddy/Tailscale Serve sends requests to. Only the named `app` **or** `warm` service is recreated. Keep the other service stopped or inactive through the existing operational plan, and retire it only after operator acceptance and separately recorded approval. No public route is created. Automatic translation is disabled, and no provider jobs belong in staging acceptance.

Use a fresh private recovery checkpoint, isolated restore, verified image receipt, database authority comparison and rollback qualification. Check the actual counts, chapter/edition checksums, account IDs, reading data and post-recovery drift before approving. The local mirror and restored cloud database are distinct identities even when their content checksums match. Never substitute an empty local schema or the restored cloud database by pointer or name alone.

## Approved execution

Approve the exact plan digest, service and routing evidence, image, database and schema, recoverable configuration, existing secret mount references and retirement scope. The five receipt files have the names used by the plan plus `.txt` and live in the existing protected receipt directory.

    pwsh -NoProfile -File .\Invoke-ApplicationGoLive.ps1 -Action Deploy -SshTarget $Target -Plan $Plan -ApprovedPlanSha256 $Approved -ReceiptDirectory $Receipts

Reuse the existing administrator password by default. If specifically approved, set `reset_iagt_password` before approval and use the launcher’s `ResetIagtPassword` action with the same parameters immediately before Deploy. Run from the authorized secret custodian's trusted interactive terminal. Enter and confirm a memorable 16–128 character ASCII passphrase with spaces allowed. Values stay hidden, never in arguments or output. The reset preserves mode and owner, refuses files with special attributes, and leaves the session signing file unchanged. Remember that a bind mount will keep the prior inode until recreation.

Verify the qualified health identity, nonempty canonical library, valid and invalid admin login, logout, protected-route denial, translation estimate and review without running a job, and personal account access separately. The launcher checks invalid login, while the owner tests successful login at the private URL. If Supabase denies existing credentials, keep Phase A separate and use the authorized account recovery process or the later native migration checkpoint.

Stop on unexpected image, database, schema, content, identity, route, secret, or resource evidence, or failed startup/authentication. Keep the pre-change image, protected configuration, and the canonical mirror unchanged for recovery. The same-database Rollback action requires rehearsed compatibility with the verified mirror. If a legacy rollback would use the Supabase-restored database, requalify its independent identity and reconcile writes first. Recover any approved reset from the existing protected escrow by authorized procedure. A plain upstream switch can expose stale content and can invalidate sessions. Preserve failure evidence, never downgrade or overwrite a database automatically.
