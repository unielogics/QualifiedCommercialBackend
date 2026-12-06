# Private partner staging versions

`tax-partner-staging.json` is the additive inline policy `qcbackend-tax-partner-staging-versions` on `qcbackend-instance-role`. It is scoped to the verified production bucket and `partner-staging/*` prefix.

New application uploads, extracted ZIP entries and sealed staging copies use that prefix. The worker reads exact versions and purges expired, unpromoted sources in bounded batches. Promoted source versions remain retained by the canonical client file and are excluded from expiry deletion. Existing bucket, document and KMS grants remain separate.

The release check used IAM simulation, not document deletion: staging version reads/deletion and prefix-specific version listing are allowed; canonical `buckets/prod/*` version deletion and version listing remain denied by this grant. No client document contents were read or changed for this permission check.

To apply the policy:

```powershell
aws iam put-role-policy --role-name qcbackend-instance-role --policy-name qcbackend-tax-partner-staging-versions --policy-document file://infra/iam/tax-partner-staging.json
```

Do not widen the prefix to enable cleanup. A cleanup permission failure must leave the source pending for retry instead of claiming it was deleted.
