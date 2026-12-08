"""手写最小 PDF，供测试构造样张（不依赖任何 PDF 库）。"""
from __future__ import annotations

_A4 = (595, 842)


def _literal(text):
    if not text.isascii():
        raise ValueError("样张文字只支持 ASCII（标准字体 Helvetica）")
    return "(" + text.translate({40: r"\(", 41: r"\)", 92: r"\\"}) + ")"


def build_pdf(pages) -> bytes:
    """每页一个 dict——

    size=(w, h)           MediaBox，默认 A4 595×842
    crop=(l, b, r, t)     CropBox（PDF 坐标，原点左下）
    rotate=0              /Rotate（顺时针度数，90 的倍数）
    fill=(r, g, b)        整页填充色（0–1）
    text=[(x, y, 文字, 字号[, (a, b, c, d)])]
                          文字起点 x/y 以页左上为原点；可选文字矩阵画纵向文字
    image=[(x, y, w, h[, (r, g, b)])]
                          2×2 纯色位图铺满该矩形（PDF 坐标，原点左下），颜色 0–255
    """
    objects = [None, None]  # 1 = Catalog，2 = Pages

    def add(body):
        objects.append(body)
        return len(objects)

    font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    page_ids = []
    for spec in pages:
        width, height = spec.get("size", _A4)
        xobjects, ops = [], []
        if "fill" in spec:
            ops.append("%.3f %.3f %.3f rg 0 0 %s %s re f" % (*spec["fill"], width, height))
        for item in spec.get("image", []):
            x, y, w, h = item[:4]
            image = add(b"<< /Type /XObject /Subtype /Image /Width 2 /Height 2 /ColorSpace /DeviceRGB"
                        b" /BitsPerComponent 8 /Length 12 >>\nstream\n" + bytes(item[4] if len(item) > 4 else (68, 153, 204)) * 4 + b"\nendstream")
            name = f"/Im{len(xobjects)}"
            xobjects.append(f"{name} {image} 0 R")
            ops.append(f"q {w} 0 0 {h} {x} {y} cm {name} Do Q")
        for item in spec.get("text", []):
            x, y, text, size = item[:4]
            a, b, c, d = item[4] if len(item) > 4 else (1, 0, 0, 1)
            ops.append(f"BT /F1 {size} Tf {a} {b} {c} {d} {x} {height - y} Tm {_literal(text)} Tj ET")
        stream = ("\n".join(ops) or " ").encode("ascii")
        content = add(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        entries = [f"/MediaBox [0 0 {width} {height}]"]
        if "crop" in spec:
            entries.append("/CropBox [%s]" % " ".join(map(str, spec["crop"])))
        if spec.get("rotate"):
            entries.append(f"/Rotate {spec['rotate']}")
        resources = f"/Font << /F1 {font} 0 R >>"
        if xobjects:
            resources += " /XObject << %s >>" % " ".join(xobjects)
        objects.append(("<</Type /Page /Parent 2 0 R %s /Resources <<%s>> /Contents %d 0 R>>"
                        % (" ".join(entries), resources, content)).encode("ascii"))
        page_ids.append(len(objects))
    objects[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects[1] = ("<< /Type /Pages /Kids [%s] /Count %d >>" % (
        " ".join(f"{number} 0 R" for number in page_ids), len(page_ids))).encode("ascii")
    out, offsets = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"), [0]
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    start = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets[1:])
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, start)
    return bytes(out)


def encrypted_pdf(user_password, owner_password=None) -> bytes:
    """带标准加密的单页样张。加密交给 reportlab（生产依赖）；上面的手写构造器不做加密。"""
    import io
    from reportlab.lib.pdfencrypt import StandardEncryption
    from reportlab.pdfgen import canvas

    out = io.BytesIO()
    book = canvas.Canvas(out, encrypt=StandardEncryption(user_password, owner_password))
    book.drawString(70, 772, "Encrypted sample.")
    book.showPage()
    book.save()
    return out.getvalue()


def filled_form_pdf():
    """Two pages, including a saved value newer than its visible appearance."""
    from io import BytesIO
    from reportlab.pdfgen.canvas import Canvas

    data = BytesIO()
    page = Canvas(data, pagesize=(420, 300), pageCompression=0)
    page.setFont("Helvetica", 16)
    page.drawString(24, 265, "Contract review")
    page.drawString(24, 207, "Reference")
    page.acroForm.textfield(name="contract_id", tooltip="Contract ID", value="OLDVALUE",
                            x=145, y=195, width=185, height=26)
    page.acroForm.checkbox(name="Approved", checked=True, x=145, y=143, size=16)
    page.drawString(24, 145, "Approved")
    page.acroForm.choice(name="Region", options=["East", "West"], value="West",
                         x=145, y=90, width=185, height=26)
    page.drawString(24, 98, "Region")
    page.acroForm.textfield(name="Blank", value="", x=145, y=48, width=185, height=26)
    page.drawString(24, 55, "Notes")
    page.showPage()
    page.drawString(24, 260, "Reviewer comments")
    page.textAnnotation("续约须在九月底前确认", Rect=(32, 186, 52, 206))
    page.highlightAnnotation("Review clause 4", Rect=(24, 230, 138, 246))
    page.showPage()
    page.save()
    pdf = data.getvalue()
    assert pdf.count(b"/V (OLDVALUE)") == 1
    # Keep byte offsets and the original appearance intact, as some form editors do.
    return pdf.replace(b"/V (OLDVALUE)", b"/V (FILLED42)")


def title_block_pdf():
    """A CAD-style title block: the form fields carry the CAD attribute names, not the printed labels."""
    from io import BytesIO
    from reportlab.pdfgen.canvas import Canvas

    data = BytesIO()
    page = Canvas(data, pagesize=(420, 300), pageCompression=0)
    page.setFont("Helvetica", 16)
    page.drawString(24, 265, "VENDOR DRAWINGS ONLY")
    page.drawString(24, 215, "DWG NO.")
    page.acroForm.textfield(name="DWG_NO", value="SDLTRON000000", x=24, y=175, width=200, height=26)
    page.drawString(24, 150, "REV")
    page.drawString(230, 150, "DATE")
    page.acroForm.textfield(name="Approval", value="0", x=24, y=110, width=200, height=26)
    page.acroForm.textfield(name="DATE", value="06/09/1993", x=230, y=110, width=160, height=26)
    page.drawString(24, 60, "NEXT ASSEMBLY")
    page.acroForm.textfield(name="Qty1", value="12", x=24, y=20, width=200, height=26)
    page.showPage()
    page.save()
    return data.getvalue()
