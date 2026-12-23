import base64
import zipfile
from io import BytesIO

import pytest
from PIL import Image

from ibex_api.modules.ad_studio.tools import attachment_tool
from ibex_api.modules.ad_studio.tools.attachment_tool import AttachmentError, prepare_attachments


def _png(size=(40, 30), mode="RGBA"):
    buf = BytesIO()
    Image.new(mode, size, (200, 30, 30, 128) if mode == "RGBA" else (200, 30, 30)).save(buf, "PNG")
    return buf.getvalue()


def _jpg():
    buf = BytesIO()
    Image.new("RGB", (50, 50), (0, 0, 200)).save(buf, "JPEG")
    return buf.getvalue()


def _item(name, data):
    return {"name": name, "data": base64.b64encode(data).decode()}


def _zip(members):
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in members:
            z.writestr(name, data)
    return buf.getvalue()


def test_images_become_png_in_order_and_keep_transparency():
    out = prepare_attachments([_item("logo.png", _png()), _item("photo.jpg", _jpg())])
    assert [n for n, _ in out] == ["logo.png", "photo.jpg"]
    logo = Image.open(BytesIO(out[0][1]))
    assert logo.format == "PNG" and logo.mode == "RGBA"
    assert Image.open(BytesIO(out[1][1])).format == "PNG"


def test_data_url_prefix_is_accepted():
    item = {"name": "qr.png", "data": "data:image/png;base64," + base64.b64encode(_png()).decode()}
    assert prepare_attachments([item])[0][0] == "qr.png"


def test_zip_is_unpacked_keeping_only_images():
    data = _zip([("brand/logo.png", _png()), ("brand/footer.jpg", _jpg()), ("notes.txt", b"hi"),
                 ("__MACOSX/brand/._logo.png", b"junk"), ("brand/.hidden.png", _png())])
    out = prepare_attachments([_item("assets.zip", data)])
    assert [n for n, _ in out] == ["logo.png", "footer.jpg"]


def test_duplicate_names_get_suffixes():
    out = prepare_attachments([_item("logo.png", _png()), _item("logo.png", _png())])
    assert [n for n, _ in out] == ["logo.png", "logo-2.png"]


def test_large_images_are_scaled_down():
    out = prepare_attachments([_item("big.png", _png(size=(3000, 1500), mode="RGB"))])
    assert max(Image.open(BytesIO(out[0][1])).size) == attachment_tool.MAX_SIDE


@pytest.mark.parametrize("items, message", [
    ([{"name": "x.png", "data": "not base64!!"}], "could not be read"),
    ([{"name": "doc.pdf", "data": base64.b64encode(b"%PDF-1.4 hello").decode()}], "not an image"),
    ([_item("empty.zip", _zip([("a.txt", b"x")]))], "no images"),
])
def test_bad_attachments_raise_user_facing_errors(items, message):
    with pytest.raises(AttachmentError, match=message):
        prepare_attachments(items)


def test_too_many_images(monkeypatch):
    monkeypatch.setattr(attachment_tool, "MAX_IMAGES", 2)
    with pytest.raises(AttachmentError, match="At most 2 images"):
        prepare_attachments([_item(f"{i}.png", _png()) for i in range(3)])


def test_zip_that_expands_too_much(monkeypatch):
    monkeypatch.setattr(attachment_tool, "MAX_UNZIPPED_BYTES", 100)
    with pytest.raises(AttachmentError, match="unpacks to more than"):
        prepare_attachments([_item("big.zip", _zip([("a.png", _png(size=(200, 200), mode="RGB"))]))])
