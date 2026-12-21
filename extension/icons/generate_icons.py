"""Generate crisp RGBA PNG icons for the Captur browser extension using pure stdlib."""
import math
import os
import struct
import zlib


def write_png(path: str, width: int, height: int, rgba_bytes: bytes) -> None:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    raw = bytearray()
    stride = width * 4
    for y in range(height):
        raw.append(0)
        raw.extend(rgba_bytes[y * stride : (y + 1) * stride])

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw), 9)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")
    with open(path, "wb") as f:
        f.write(png)


def sd_rounded_box(px: float, py: float, cx: float, cy: float, hx: float, hy: float, r: float) -> float:
    qx = abs(px - cx) - (hx - r)
    qy = abs(py - cy) - (hy - r)
    return math.hypot(max(qx, 0.0), max(qy, 0.0)) + min(max(qx, qy), 0.0) - r


def sd_segment(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    pax, pay = px - ax, py - ay
    bax, bay = bx - ax, by - ay
    denom = bax * bax + bay * bay
    h = 0.0 if denom == 0.0 else max(0.0, min(1.0, (pax * bax + pay * bay) / denom))
    return math.hypot(pax - bax * h, pay - bay * h)


def blend(dst, src_rgb, alpha: float):
    a = max(0.0, min(1.0, alpha))
    return (
        dst[0] * (1.0 - a) + src_rgb[0] * a,
        dst[1] * (1.0 - a) + src_rgb[1] * a,
        dst[2] * (1.0 - a) + src_rgb[2] * a,
        min(1.0, dst[3] + a * (1.0 - dst[3])),
    )


def render_icon(size: int) -> bytes:
    bg_slate = (22.0, 25.0, 30.0)       # #16191E
    bezel = (39.0, 45.0, 55.0)          # #272D37
    cobalt = (47.0, 124.0, 246.0)       # #2F7CF6
    cobalt_hi = (106.0, 166.0, 255.0)   # #6AA6FF
    amber = (232.0, 155.0, 45.0)        # #E89B2D
    crisp = (241.0, 244.0, 248.0)       # #F1F4F8

    ss = 4
    inv_ss = 1.0 / ss
    out = bytearray(size * size * 4)
    aa_px = 1.25 / size  # Normalized edge softness

    for y in range(size):
        for x in range(size):
            acc_r = acc_g = acc_b = acc_a = 0.0
            for sy in range(ss):
                for sx in range(ss):
                    u = (x + (sx + 0.5) * inv_ss) / size
                    v = (y + (sy + 0.5) * inv_ss) / size

                    # Rounded chassis
                    d_box = sd_rounded_box(u, v, 0.5, 0.5, 0.45, 0.45, 0.19)
                    if d_box > aa_px:
                        continue

                    col = (bg_slate[0], bg_slate[1], bg_slate[2], 1.0)
                    # Subtle top-left inner sheen + border ring
                    if -0.045 < d_box <= 0.0:
                        col = blend(col, bezel, 0.85)

                    # Cobalt capture ring / aperture around center
                    dist_c = math.hypot(u - 0.5, v - 0.5)
                    d_ring = abs(dist_c - 0.275) - 0.042
                    if d_ring < aa_px:
                        ring_alpha = max(0.0, min(1.0, (aa_px - d_ring) / (2.0 * aa_px)))
                        t = max(0.0, min(1.0, 1.0 - (v - 0.22) / 0.56))
                        rc = (
                            cobalt[0] * (1.0 - 0.35 * t) + cobalt_hi[0] * (0.35 * t),
                            cobalt[1] * (1.0 - 0.35 * t) + cobalt_hi[1] * (0.35 * t),
                            cobalt[2] * (1.0 - 0.35 * t) + cobalt_hi[2] * (0.35 * t),
                        )
                        col = blend(col, rc, ring_alpha)

                    # Crisp downward arrow inside aperture
                    d_stem = sd_segment(u, v, 0.5, 0.33, 0.5, 0.57) - 0.042
                    d_l = sd_segment(u, v, 0.385, 0.475, 0.5, 0.595) - 0.040
                    d_r = sd_segment(u, v, 0.615, 0.475, 0.5, 0.595) - 0.040
                    d_tray = sd_segment(u, v, 0.39, 0.665, 0.61, 0.665) - 0.032
                    d_arrow = min(d_stem, d_l, d_r, d_tray)
                    if d_arrow < aa_px:
                        arrow_alpha = max(0.0, min(1.0, (aa_px - d_arrow) / (2.0 * aa_px)))
                        col = blend(col, crisp, arrow_alpha)

                    # Subtle amber recording/indicator dot at top-right inside chassis
                    d_dot = math.hypot(u - 0.77, v - 0.23) - 0.055
                    if d_dot < aa_px:
                        dot_alpha = max(0.0, min(1.0, (aa_px - d_dot) / (2.0 * aa_px)))
                        col = blend(col, amber, dot_alpha)

                    box_alpha = max(0.0, min(1.0, (aa_px - d_box) / (2.0 * aa_px)))
                    acc_r += col[0] * box_alpha
                    acc_g += col[1] * box_alpha
                    acc_b += col[2] * box_alpha
                    acc_a += box_alpha

            samples = ss * ss
            a_final = acc_a / samples
            idx = (y * size + x) * 4
            if a_final > 0.001:
                out[idx] = int(max(0, min(255, round(acc_r / acc_a))))
                out[idx + 1] = int(max(0, min(255, round(acc_g / acc_a))))
                out[idx + 2] = int(max(0, min(255, round(acc_b / acc_a))))
                out[idx + 3] = int(max(0, min(255, round(a_final * 255.0))))

    return bytes(out)


def main() -> None:
    out_dir = os.path.dirname(os.path.abspath(__file__))
    for sz in (16, 32, 48, 128):
        write_png(os.path.join(out_dir, f"icon{sz}.png"), sz, sz, render_icon(sz))
    print("Generated icons 16, 32, 48, 128 successfully.")


if __name__ == "__main__":
    main()
