# Field Desk application handoff

`POST /dealer-os/field-desk/applications` defaults to `small_business_fast_working_capital`. Only this program and explicitly selected `small_business_ez_term` are accepted. It reuses the existing prospect/company/contact pipeline, recording permission and an opaque referral reference; it creates no borrower intake, bank connection, room PIN or outbound communication.

The additive `0346_field_desk_handoffs` migration follows `0345_ez_term_drafts`. Actor/request and prospect/program constraints, together with actor and prospect row locks, protect retries. The same request key with changed details returns 409. Existing duplicate identity checks are retained. Lists and detail reads use existing prospect role, entitlement and ownership/assignment rules, with private no-store responses.

The applicant link is an entry reference, never an authorization token. UltraFlex linking requires the existing protected session, both verified contact channels, matching contact identity and explicit progress-sharing consent. EZ Term linking requires the existing verified saved-draft submission and consent. Archived, reassigned, already converted or mismatched records are not relinked. Field attribution is additive and does not replace original source/ad metadata. Rep reads expose only saved milestones; field provenance is stripped from AI/lender snapshots.

The same canonical public intake, existing business/identity/document verification, application authorizations and concierge remain in use. Progress-sharing permission does not opt anyone into SMS, WhatsApp or marketing. No provider is called by the new referral service.

Validation: 156 targeted tests passed across new handoff, sessions, UltraFlex application/documents/progress/quick start, EZ Term drafts/reviews and existing prospect pipeline. Changed Python files pass Ruff. `test_field_desk_postgres.py` additionally exercises upgrade/downgrade and three competing requests on a private disposable PostgreSQL cluster in Linux CI (`QC_TEST_PRIVATE_POSTGRES=1`); it is skipped on the local Windows setup. SQLite tests do not establish PostgreSQL lock behavior.

The full local regression run stopped after 3,705 passes at an unrelated earnings-plan text expectation (`test_to_finish_is_one_list_in_step_order`); it is not represented as a green full suite. Review CI separately.

Release only after coordinated review: additive migration/API, then public website, then Field Desk. Preserve existing feature grants and rollout switches. Test controlled synthetic accounts through hosted sign-in before wider release. Roll back Field Desk first, then the website; retain handoff audit records and the additive table. Do not routinely downgrade a populated table. No production migration or borrower record was modified during implementation.
