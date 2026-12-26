# Platform email design

The backend writes one HTML document and a plain-text alternative. `app/services/email/design.py` owns layout, spacing, typography, image sources and action styles. Staff summaries, application offers, file updates, marketing, permission choices and Pipeline reminders have their own interiors. Other senders can continue supplying plain text or a rich fragment. `app/services/email/social_footer.py` prepares the alternatives and detects the document marker so forwarding a prepared draft through another layer cannot wrap it twice.

## Where to make changes

* Add new content with `design.paragraph`, `section`, `facts`, `note`, `button` and `legal`. Pass plain values into these helpers. Use trusted interior markup for `render`. Only the marketing parser should handle user-authored campaign HTML and scoped CSS.
* Prepare the outbox draft before recording it. Pass both bodies to the existing provider. The SES simple, SES raw and delegated Gmail paths also apply the shared design. Keep headers, consent, suppression, recipient selection and retry policy in the owning service.
* Never put secrets in the subject, preview text, filenames or image URLs. Declare link tokens and codes in `Draft.secrets`. History stores the redacted alternatives. In KMS-backed deployments, large messages have a per-message Fernet key protected by the configured KMS key. Existing ciphertext remains readable.
* The production Pipeline WhatsApp destination comes from Playbook branding. The educational email contact button uses the published support line. File follow-ups keep their original short reference, Reply-To and signed opt-out. Security codes and email consent requests avoid promotional actions. Social invitations use linked PNGs in HTML and accessible destinations in the text alternative.
* Use the public fixed artwork in `app/static/mail/v1`. When changing an image, publish a new immutable version, keep the old assets available for delivered mail, and update the dashboard's bundled image map and exact URL list. Previews never need to fetch these icons.
* Clerk-managed authentication and Google-generated calendar notifications use the providers' own templates. Platform appointment messages and their attached calendar entries still go through the application transport.

## Verification

Run the mail design, email social footer, lead alert, connection alert, working capital alert, marketing content, permission, pipeline email, pipeline follow-up and outbox tests. Inspect the HTML and text parts of the serialized messages. Verify a narrow viewport, an image-blocked view and a wide view. Review a signed action as a preview only.

The public image endpoint is `GET /api/v1/public/mail-assets/v1/{name}.png`. It returns only the fixed artwork. After release, compare the production response bytes with the repository copies. Check Pipeline, Communications and Email Marketing for image fidelity and disabled links. This change does not enqueue new messages, replay historical notifications or require a database migration.
