"""Render clearly fictitious EN/ES review samples and reusable preparation PDFs."""
import argparse
from datetime import UTC, datetime
from pathlib import Path

import fitz

from app.services.blueprint_pdf import (
    DEFAULT_BRANDING,
    render_blueprint_pdf,
    render_preparation_guide,
)
from app.services.blueprint_reports import report_copy

parser=argparse.ArgumentParser()
parser.add_argument("--output",type=Path,required=True)
parser.add_argument("--resources",type=Path)
args=parser.parse_args()
args.output.mkdir(parents=True,exist_ok=True)
current={"status":"preliminary","program_results":[{"program_key":"illustration","program_name":"Illustrative term financing","criteria_version":4,"terms_version":3,"effective_date":"2026-12-01","scenarios":[{"financing_amount":50000,"net_cash":47500,"monthly_payment":1250},{"financing_amount":75000,"net_cash":72000,"monthly_payment":1600}],"required_annual_earnings":{"minimum":30000,"maximum":42000}}]}
for locale in ("en","es"):
    guide=render_preparation_guide(locale)
    if args.resources:
        args.resources.mkdir(parents=True,exist_ok=True)
        (args.resources/f"funding-preparation-guide-{locale}.pdf").write_bytes(guide)
    report=report_copy({"annual_revenue":200000,"tax_income":60000,"requested_amount":75000,"interest":3000,"depreciation":2000,"has_term_loans":False,"more_than_two_mcas":False,"debts":[]},current,None,locale)
    report.update(sample=True,reference="SAMPLE / 01",branding=DEFAULT_BRANDING)
    content=render_blueprint_pdf(report,{"name":"Example Owner","business_name":"Example Business"},locale,datetime(2026,12,9,tzinfo=UTC))
    for name,pdf in (("blueprint",content),("guide",guide)):
        (args.output/f"{name}-{locale}.pdf").write_bytes(pdf)
        doc=fitz.open(stream=pdf,filetype="pdf")
        for index,page in enumerate(doc):
            page.get_pixmap(matrix=fitz.Matrix(1.3,1.3)).save(str(args.output/f"{name}-{locale}-{index+1}.png"))
        print(name,locale,len(doc),"pages")
