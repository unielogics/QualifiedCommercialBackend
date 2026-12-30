"""Source for Clerk's shared email/invitation template.

Updating this module does not send mail or change the provider's template.
Preview and publish through Clerk. Only the provider supplies the action URL.
"""

from app.services.email import design

LOAN = "{{#if invitation.public_metadata.loan_portal_invite}}"
OTHER = "{{else}}"
END = "{{/if}}"
SUBJECT = (
    LOAN
    + "Your invitation to manage your loan with Qualified Commercial"
    + OTHER
    + "Your invitation to Qualified Commercial"
    + END
)
FONT = "Arial,Helvetica,sans-serif"
TABLE = 'role="presentation" cellpadding="0" cellspacing="0" border="0"'


def _features() -> str:
    items = [
        ("Track your payments", "Check your balance, due dates and payment history."),
        (
            "Report a bank transfer",
            "Check your loan for available wire or ACH instructions. After sending funds through your own bank, upload a PDF or photo of the confirmation. We’ll verify receipt before applying the payment.",
        ),
        ("Message our team", "Ask about a payment or get help with your loan in the portal."),
    ]
    rows = []
    for i, (title, text) in enumerate(items, start=1):
        rows.append(
            f'<tr><td width="34" valign="top" style="padding:7px 0">'
            f'<div style="width:24px;height:24px;border-radius:12px;text-align:center;'
            f'background:#dbf3ee;color:#00685f;font:bold 13px/24px {FONT}">{i}</div></td>'
            f'<td style="padding:6px 0 11px;font:15px/22px {FONT};color:#41596d">'
            f'<strong style="font:bold 16px/24px {FONT};color:#102b43">{title}</strong><br>{text}</td></tr>'
        )
    return f'<table {TABLE} width="100%" style="margin:0 0 12px">{"".join(rows)}</table>'


def _follow() -> str:
    links = []
    for label, url in (("Instagram", design.INSTAGRAM_URL), ("Facebook", design.FACEBOOK_URL)):
        links.append(
            f'<td style="padding:0 10px"><a href="{url}" style="display:inline-block;'
            f'padding:8px 0;color:#00685f;font:bold 14px/24px {FONT};text-decoration:none">'
            f"{design.icon(label.lower(), 24, inline=True)}&nbsp;{label}</a></td>"
        )
    return f"""
    <div style="border-top:1px solid #d8e6eb;padding:20px 0 0;margin-top:24px;text-align:center">
      <strong style="color:#102b43;font:bold 16px/24px {FONT}">Stay in touch</strong>
      <table {TABLE} align="center" style="margin:2px auto 8px"><tr>{"".join(links)}</tr></table>
      <div style="font:13px/20px {FONT};color:#526978">
        <a href="mailto:support@qualifiedcommercial.com" style="color:#365768">support@qualifiedcommercial.com</a><br>
        &copy; {{{{current_year}}}} Qualified Commercial LLC
      </div>
    </div>"""


def invitation_template() -> dict[str, str]:
    """No account names, balances, internal IDs, or sign-in tickets in the source."""
    heading = (
        LOAN + "Manage your loan online" + OTHER + "You’re invited to Qualified Commercial" + END
    )
    # The shared renderer clips the preview text at 150 characters, including tags.
    preheader = (
        LOAN + "Check payments, report transfers and get help." + OTHER + "Join your workspace." + END
    )
    # Keep both links on Clerk's original invitation destination. A link to the
    # public login page would drop the recipient-specific invitation ticket.
    content = (
        LOAN
        + design.paragraph(
            "You’re invited to the Qualified Commercial loan portal. Once you accept, open Loans to manage your account."
        )
        + _features()
        + OTHER
        + design.paragraph("Accept your invitation to access your Qualified Commercial workspace.")
        + END
        + f"""
        <table {TABLE} style="margin:0 0 16px"><tr><td align="center" bgcolor="#00685f"
        style="border-radius:8px;mso-padding-alt:14px 22px">
        <a href="{{{{action_url}}}}" style="display:block;padding:14px 22px;text-decoration:none;
        font:bold 16px/22px {FONT};color:#ffffff">Accept invitation</a></td></tr></table>
        <div style="font:14px/21px {FONT};color:#526978">
        Use the email address that received this invitation. This link expires in {{{{invitation.expires_in_days}}}} days.
        <br>If the button doesn’t work, <a style="color:#00685f" href="{{{{action_url}}}}">open your invitation here</a>.
        </div>"""
        + _follow()
    )
    return {
        "subject": SUBJECT,
        "body": design.render(SUBJECT, content, title=heading, preheader=preheader, social=False),
    }
