"""Guidance for a single requested Field Desk link. No applicant data in the copy."""

from html import escape

from app.services.email import design


def _step(number: int, heading: str, copy: str) -> str:
    return (
        '<tr><td width="42" valign="top" style="padding:0 0 16px">'
        '<div style="background:#e3f6f2;border-radius:16px;width:30px;text-align:center;'
        f'font:bold 15px/30px Arial,sans-serif;color:#00685f">{number}</div></td>'
        '<td valign="top" style="padding:2px 0 16px;font:15px/22px Arial,sans-serif;color:#304b5e">'
        f'<strong style="color:#102b43">{escape(heading)}</strong><br>{escape(copy)}</td></tr>'
    )


def application_email(url: str, *, es: bool, ultraflex: bool) -> tuple[str, str, str]:
    product = "UltraFlex" if ultraflex else "EZ Term"
    if es:
        subject = "Continúe su solicitud"
        intro = f"Abra su solicitud de {product} en su propio dispositivo. Tenga a mano su teléfono y acceso a su correo."
        steps = [
            (
                "Verifique sus datos",
                "Use el correo y el teléfono que dio a su representante. Verifique ambos en la solicitud."
                if ultraflex
                else "Use los datos que dio a su representante. Elija Guardar y continuar para verificar su correo.",
            ),
            (
                "Elija si desea compartir el progreso",
                "Seleccione «Compartir progreso con mi representante» para que pueda ver el estado de su solicitud.",
            ),
            (
                "Revise la solicitud",
                "Confirme los datos del negocio y el monto. Siga las instrucciones para enviar los documentos que se le pidan.",
            ),
        ]
        label = "Pasos a seguir"
        privacy = "No comparta códigos ni su PIN. Suba documentos solo en el portal seguro. Si no pidió este enlace, ignore el mensaje."
    else:
        subject = "Continue your application"
        intro = f"Open your {product} application on your own device. Have your phone and email handy."
        steps = [
            (
                "Verify your contact details",
                "Verify the same email and phone number you gave your rep."
                if ultraflex
                else "Use the details you gave your representative. Choose Save & resume to verify your email.",
            ),
            (
                "Choose whether to share progress",
                "Select “Share progress with my representative” if you want your rep to see status updates."
                if ultraflex
                else "Select “Share progress with my field representative” if you want your rep to see status updates.",
            ),
            (
                "Review your application",
                "Check the business details and amount. Follow the prompts for any required documents.",
            ),
        ]
        label = "What happens next"
        privacy = "Keep codes and your PIN private. Upload documents only in the secure portal. If you didn’t request this link, ignore this email."

    text = "\n\n".join(
        [intro, subject, url, label]
        + [f"{n}. {title}\n{copy}" for n, (title, copy) in enumerate(steps, 1)]
        + [privacy]
    )
    rows = "".join(_step(n, *step) for n, step in enumerate(steps, 1))
    content = (
        design.paragraph(intro)
        + design.button(subject, url)
        + design.section(label)
        + '<table role="presentation" width="100%" border="0" cellpadding="0" cellspacing="0">'
        + rows
        + '</table><div style="border-top:1px solid #dce6eb">'
        + design.note(privacy)
        + "</div>"
    )
    html = design.render(
        subject,
        content,
        eyebrow=product,
        title="Su enlace de solicitud" if es else "Your application link",
        preheader=intro,
        locale="es" if es else "en",
        social=False,
    )
    return subject, text, html
