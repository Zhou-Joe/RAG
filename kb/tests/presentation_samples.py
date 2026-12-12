"""Small in-memory PowerPoint packages for upload and ingestion tests."""
from io import BytesIO
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile


def pptx_bytes(*slides, png=None):
    """Return a PPTX with one text box per slide and an optional image on slide 1."""
    presentation = "http://schemas.openxmlformats.org/presentationml/2006/main"
    drawing = "http://schemas.openxmlformats.org/drawingml/2006/main"
    office = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    rels = "http://schemas.openxmlformats.org/package/2006/relationships"
    mime = "application/vnd.openxmlformats-officedocument.presentationml"
    ids, relationships, content_types = [], [], []
    output = BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        archive.writestr("_rels/.rels", f'<Relationships xmlns="{rels}">'
                         f'<Relationship Id="rId1" Type="{office}/officeDocument" Target="ppt/presentation.xml"/>'
                         '</Relationships>')
        for number, text in enumerate(slides, 1):
            path = f"slides/slide{number}.xml"
            ids.append(f'<p:sldId id="{255 + number}" r:id="rId{number}"/>')
            relationships.append(f'<Relationship Id="rId{number}" Type="{office}/slide" Target="{path}"/>')
            content_types.append(f'<Override PartName="/ppt/{path}" ContentType="{mime}.slide+xml"/>')
            picture = ""
            if number == 1 and png is not None:
                picture = f'<p:pic><p:blipFill><a:blip xmlns:r="{office}" r:embed="rId1"/></p:blipFill></p:pic>'
                content_types.append('<Default Extension="png" ContentType="image/png"/>')
                archive.writestr("ppt/media/photo.png", png)
                archive.writestr("ppt/slides/_rels/slide1.xml.rels", f'<Relationships xmlns="{rels}">'
                                 f'<Relationship Id="rId1" Type="{office}/image" Target="../media/photo.png"/>'
                                 '</Relationships>')
            archive.writestr("ppt/" + path, f'<p:sld xmlns:p="{presentation}" xmlns:a="{drawing}">'
                             '<p:cSld><p:spTree><p:sp><p:txBody><a:bodyPr/><a:lstStyle/>'
                             f'<a:p><a:r><a:t>{escape(text)}</a:t></a:r></a:p>'
                             f'</p:txBody></p:sp>{picture}</p:spTree></p:cSld></p:sld>')
        archive.writestr("ppt/presentation.xml", f'<p:presentation xmlns:p="{presentation}" xmlns:r="{office}">'
                         f'<p:sldIdLst>{"".join(ids)}</p:sldIdLst></p:presentation>')
        archive.writestr("ppt/_rels/presentation.xml.rels",
                         f'<Relationships xmlns="{rels}">{"".join(relationships)}</Relationships>')
        archive.writestr("[Content_Types].xml",
                         '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                         '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                         f'<Override PartName="/ppt/presentation.xml" ContentType="{mime}.presentation.main+xml"/>'
                         f'{"".join(content_types)}</Types>')
    return output.getvalue()
