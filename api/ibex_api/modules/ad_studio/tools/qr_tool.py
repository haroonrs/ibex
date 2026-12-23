"""QR code generation for flyers — a real, scannable code encoding exactly
the URL the user entered (no redirect or tracking service in between)."""
import qrcode
from PIL import Image


def make_qr(url: str, size: int, border: int = 4) -> Image.Image:
    """Returns a size x size RGB QR image, black on white, with a `border`
    module quiet zone (the standard is 4; pass less only when the caller
    surrounds the code with extra white space). Modules are scaled by a
    whole number of pixels (nearest-neighbour) so edges stay crisp, then
    centred on white."""
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=1, border=border)
    qr.add_data(url)
    qr.make(fit=True)
    raw = qr.make_image(fill_color="black", back_color="white").get_image().convert("RGB")
    scale = max(1, size // raw.width)
    sharp = raw.resize((raw.width * scale, raw.height * scale), Image.NEAREST)
    out = Image.new("RGB", (size, size), "white")
    out.paste(sharp, ((size - sharp.width) // 2, (size - sharp.height) // 2))
    return out
