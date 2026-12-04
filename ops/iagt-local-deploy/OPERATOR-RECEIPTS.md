# Protected operator receipts

Each receipt is a private file with extension .txt. The plan pins the SHA-256 of its exact bytes. Values below describe the existing launcher interface and never belong in Git.

| Receipt | Record |
| --- | --- |
| backup_receipt | JSON with PASS status, encrypted archive_sha256, machine_sha256, database, schema, completed_at_utc. Approve an appropriate backup_valid_until_utc in the plan. Keep the existing backup tool's destination-verification result. |
| restore_receipt | JSON with PASS status, archive_sha256 equal to the backup digest, and release equal to the private-owner Git SHA. Record full recovery comparisons from the isolated copy without including protected contents. |
| staged_test_receipt | JSON with PASS status, image, release, owner_mapping_sha256. Record the isolated site staging evidence for the installed Serve version, identity, image and app. |
| ingress_receipt | Trusted HTTPS route/scope, kernel peer, site origin, proxy rollback proof, and actual rejection of other paths. |
| image_receipt | Reviewed commit, tree, exact image digest, source provenance and staging identity. |
| rollback_receipt | Prior service/image/Compose digest, prior HTTPS route/served build, fresh compatible database and verified recovery decision. |
| data_authority_receipt | Selected DB system ID, app role, existing owner UUID mapping hash, matching content/state inventory, and external/persistent file dependencies. |

Use the existing pinned backup tooling with BackupCheckout, BackupEnvironment and BackupScopeManifest. The Backup action requires the independent ApprovedBackupScopeSha256. Deployment and rollback approvals are separate from backup approval. Read evidence and record approval locally, then pass the exact owner-approved plan digest. A checksum identifies the evidence bytes. The operator establishes the evidence and authority they represent.
