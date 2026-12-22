"""Produce bengali_summary.pdf and corrections.pdf using fpdf2 + HarfBuzz shaping."""
from fpdf import FPDF

FONT_PATH = "/usr/local/share/fonts/sahayak-bengali/NotoSansBengali-Regular.ttf"


def make_bengali_summary():
    pdf = FPDF()
    pdf.set_margins(left=20, top=15, right=20)
    pdf.add_font("NotoSansBengali", "", FONT_PATH)

    pdf.add_page()
    pdf.set_font("NotoSansBengali", size=13)
    pdf.set_text_shaping(True)

    paragraphs = [
        "এই রিপোর্টে জার্মানির ১৫টি পাবলিক বিশ্ববিদ্যালয়ের ইংরেজি-ভাষায় Cybersecurity মাস্টার্স প্রোগ্রামের বিস্তারিত তথ্য সংকলন করা হয়েছে।",
        "সবগুলো প্রতিষ্ঠান সরকারি/পাবলিক; সব প্রোগ্রামে টিউশন ফ্রি (শুধু সেমেস্টার ফি €২০০-৩০০)।",
        "প্রতিটি প্রোগ্রামের সময়কাল ২ বছর (৪ সেমিস্টার), ৯০ ECTS।",
        "সংশোধনসমূহ (২০২৬-১২-২০):",
        "   • Hasso Plattner School (HPI)—বেসরকারি প্রতিষ্ঠান—তালিকা থেকে বাদ দেওয়া হয়েছে।",
        "   • TU Berlin-এর প্রোগ্রামের নাম 'M.Sc. Computer Science (Informatik)' করা হয়েছে।",
        "   • যাচাই না হওয়া তথ্যগুলোতে [unverified] লেবেল যুক্ত করা হয়েছে।",
        "   • নতুন কোনো বিশ্ববিদ্যালয় যোগ করা হয়নি।",
        "⚠ সতর্কতা: আবেদনের আগে অফিসিয়াল ওয়েবসাইটে সব তথ্য যাচাই করে নিন।",
        "[unverified] চিহ্নিত বিষয়গুলো আনুষ্ঠানিকভাবে নিশ্চিত হয়নি।",
        "রিপোর্টের সম্পূর্ণ তথ্য /workspace/report.pdf ও /workspace/university_comparison.xlsx ফাইলে পাওয়া যায়।",
        "গবেষণা তারিখ: ডিসেম্বর ২০২৬।",
    ]

    for p in paragraphs:
        # Separate paragraph with a small gap
        pdf.ln(2)
        pdf.multi_cell(w=0, h=8, text=p)

    pdf.output("/workspace/bengali_summary.pdf")
    print("Generated /workspace/bengali_summary.pdf")


def make_corrections():
    pdf = FPDF()
    pdf.set_margins(left=20, top=15, right=20)
    pdf.add_page()
    pdf.set_font("Helvetica", size=16, style="B")
    pdf.cell(0, 12, "Corrections", new_x="LMARGIN", new_y="NEXT", align="C")
    pdf.ln(5)

    pdf.set_font("Helvetica", size=11)
    bullets = [
        "- Removed HPI (Hasso Plattner School, Mannheim) from the university list.",
        "  Reason: privately funded by SAP foundation; not a public institution.",
        "",
        "- Corrected TU Berlin program name from 'Computational Network Engineering' to 'M.Sc. Computer Science (Informatik)' -- the actual official English-taught master's programme.",
        "",
        "- URLs and data that could not be verified from official pages are marked [unverified].",
        "",
        "- No additional university was added because no other official English-taught",
        "  cybersecurity master's page could be verified during this research cycle.",
        "",
        "Date of corrections: 2026-12-20",
    ]

    for b in bullets:
        if b == "":
            pdf.ln(2)
            continue
        pdf.multi_cell(0, 7, b)
        pdf.ln(2)

    pdf.output("/workspace/corrections.pdf")
    print("Generated /workspace/corrections.pdf")


if __name__ == "__main__":
    make_bengali_summary()
    make_corrections()
