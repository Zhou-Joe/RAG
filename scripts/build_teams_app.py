"""Build the EnGenie Teams bot ZIP locally from public metadata and the app avatar."""

import argparse
from io import BytesIO
import json
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from PIL import Image, ImageChops, ImageFilter, ImageOps


AVATAR = Path(__file__).resolve().parents[1] / "static" / "img" / "engenie-front.png"
MANIFEST_VERSION = "1.19"


def _app_id(value):
    try:
        app_id = UUID(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a Microsoft application UUID") from None
    if not app_id.int:
        raise argparse.ArgumentTypeError("the application UUID cannot be all zeros")
    return str(app_id)


def _public_url(value):
    # Manifest links are visible to installers. Reject credentials and signed links.
    try:
        url = urlsplit(value)
        if (url.scheme == "https" and url.hostname and url.username is None and "?" not in value and "#" not in value
                and url.port != 0 and len(value) <= 2048 and "\\" not in value
                and all(c.isprintable() and not c.isspace() for c in value)):
            return value
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("use a public HTTPS URL without credentials, query parameters or fragments")


def _manifest(args):
    return {
        "$schema": f"https://developer.microsoft.com/json-schemas/teams/v{MANIFEST_VERSION}/MicrosoftTeams.schema.json",
        "manifestVersion": MANIFEST_VERSION,
        "version": "1.0.0",
        "id": args.manifest_id or args.app_id,
        "developer": {
            "name": "EnGenie",
            "websiteUrl": args.website,
            "privacyUrl": args.privacy,
            "termsOfUseUrl": args.terms,
        },
        "name": {"short": "EnGenie", "full": "EnGenie"},
        "description": {
            "short": "Ask EnGenie questions in personal and group chats.",
            "full": "Chat with EnGenie directly or mention @EnGenie in a group chat to ask a question.",
        },
        "icons": {"color": "color.png", "outline": "outline.png"},
        "accentColor": "#0064FF",
        "bots": [{
            "botId": args.app_id,
            "scopes": ["personal", "groupChat"],
            "isNotificationOnly": False,
            "supportsFiles": False,
        }],
    }


def _png(image):
    data = BytesIO()
    image.save(data, "PNG")
    return data.getvalue()


def _icons():
    with Image.open(AVATAR) as image:
        avatar = image.convert("RGBA")
    # Ignore nearly transparent edge pixels when centering the 120 px safe area.
    mask = avatar.getchannel("A").point(lambda alpha: 255 if alpha >= 128 else 0)
    bounds = mask.getbbox()
    mark = ImageOps.contain(avatar.crop(bounds), (120, 120), Image.Resampling.LANCZOS)
    color = Image.new("RGB", (192, 192), "white")
    color.paste(mark, ((192 - mark.width) // 2, (192 - mark.height) // 2), mark)

    # Trace the same silhouette at 4x resolution for a smooth white line at 32 px.
    def frame(layer):
        return ImageOps.expand(ImageOps.pad(layer.crop(bounds), (108, 108)), border=10)

    shape = frame(mask)
    edge = ImageChops.subtract(shape.filter(ImageFilter.MaxFilter(7)), shape.filter(ImageFilter.MinFilter(7)))
    # The dark ink on the avatar carries its eyes and smile.
    ink = avatar.convert("L").point(lambda luminance: 255 if luminance < 69 else 0)
    strokes = ImageChops.lighter(edge, frame(ImageChops.multiply(mask, ink)))
    outline = Image.new("RGBA", (32, 32), "white")
    outline.putalpha(strokes.resize(outline.size, Image.Resampling.LANCZOS))
    return _png(color), _png(outline)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-id", required=True, type=_app_id, help="Microsoft app ID of the bot")
    parser.add_argument("--manifest-id", type=_app_id, help="Teams app ID if different from the bot app ID")
    parser.add_argument("--base-url", type=_public_url,
                        help="HTTPS root of EnGenie, including any mount path, to use its built-in Teams pages")
    parser.add_argument("--website", type=_public_url, help="application support website")
    parser.add_argument("--privacy", type=_public_url, help="privacy policy URL")
    parser.add_argument("--terms", type=_public_url, help="terms of use URL")
    parser.add_argument("--output", required=True, type=Path, help="destination ZIP file")
    args = parser.parse_args(argv)
    explicit = (args.website, args.privacy, args.terms)
    if args.base_url:
        if any(explicit):
            parser.error("use --base-url alone or supply --website, --privacy and --terms together")
        # Append to the site root so reverse proxy mount paths survive.
        args.website = args.base_url.rstrip("/") + "/teams/"
        args.privacy = args.website + "privacy/"
        args.terms = args.website + "terms/"
        if len(args.privacy) > 2048:
            parser.error("--base-url is too long to form Teams page URLs")
    elif not all(explicit):
        parser.error("provide --base-url or all three of --website, --privacy and --terms")
    if args.output.suffix.lower() != ".zip":
        parser.error("--output must be a .zip file")

    manifest = json.dumps(_manifest(args), indent=2).encode("utf-8")
    color, outline = _icons()
    package = BytesIO()
    with ZipFile(package, "w") as archive:
        for name, data in (("manifest.json", manifest), ("color.png", color), ("outline.png", outline)):
            archive.writestr(ZipInfo(name), data, compress_type=ZIP_DEFLATED)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(package.getvalue())
    print(f"Created {args.output}")


if __name__ == "__main__":
    main()
