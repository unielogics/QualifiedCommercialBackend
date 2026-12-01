"""Print one private, preformatted terms schedule in a dedicated process."""

import json
import sys
from contextlib import redirect_stdout
from io import BytesIO
from zipfile import ZipFile


def _print(document):
    try:
        from weasyprint import HTML
    except (ImportError, OSError):
        # Desktop installations can lack native Pango. This process owns the
        # fallback renderer until it exits, even under concurrent API requests.
        import fitz

        from app.services.operating_plan_pdf import _render_pymupdf

        with fitz.open(stream=_render_pymupdf(document["html"]), filetype="pdf") as pdf:
            pdf.set_metadata({"title": document["title"], "author": "Qualified Commercial"})
            for number, page in enumerate(pdf, 1):
                if number > 1:
                    page.insert_text(
                        (32, 19),
                        document["title"] + " (continued)",
                        fontsize=8,
                        color=(0.1, 0.25, 0.34),
                    )
                footer = f"{document['footer']} | Page {number} of {len(pdf)}"
                page.insert_text(
                    (32, page.rect.height - 16), footer, fontsize=8, color=(0.28, 0.37, 0.43)
                )
            return pdf.tobytes(garbage=3, deflate=True)
    return HTML(string=document["html"]).write_pdf()


if __name__ == "__main__":
    output = BytesIO()
    with redirect_stdout(sys.stderr):
        with ZipFile(output, "w") as archive:
            for kind, layout in json.load(sys.stdin.buffer).items():
                archive.writestr(kind, _print(layout))
    sys.stdout.buffer.write(output.getvalue())
