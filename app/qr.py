"""SVG QR code generation with segno (pure Python, no external services)."""
import io

import segno


def make_qr_svg(data: str, scale: int = 6, border: int = 2, dark: str = "#0f172a") -> str:
    qr = segno.make(data, error="m")
    buf = io.BytesIO()
    qr.save(buf, kind="svg", scale=scale, border=border, dark=dark, light="#ffffff",
            xmldecl=False, svgns=True, omitsize=False)
    return buf.getvalue().decode("utf-8")
