"""
Zero-dependency ISO/IEC 18004 QR Code SVG Generator (Versions 1-4, Byte Mode, EC Level M).
Used for Labour Link Digital Site Attendance QR codes without external pip dependencies.
"""

from html import escape as _html_escape


# GF(256) with primitive polynomial x^8 + x^4 + x^3 + x^2 + 1 (0x11d)
_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator_poly(deg: int) -> list:
    poly = [1]
    for i in range(deg):
        nxt = [0] * (len(poly) + 1)
        root = _GF_EXP[i]
        for j, coef in enumerate(poly):
            nxt[j] ^= coef
            nxt[j + 1] ^= _gf_mul(coef, root)
        poly = nxt
    return poly


def _rs_remainder(data: list, ec_count: int) -> list:
    gen = _rs_generator_poly(ec_count)
    res = list(data) + [0] * ec_count
    for i in range(len(data)):
        factor = res[i]
        if factor != 0:
            for j in range(1, len(gen)):
                res[i + j] ^= _gf_mul(gen[j], factor)
    return res[len(data):]


# QR Specs for EC Level M (versions 1..4)
# (version, size, total_data_codewords, ec_per_block, num_blocks, alignment_centers)
_VERSION_SPECS_M = [
    (1, 21, 16, 10, 1, []),
    (2, 25, 28, 16, 1, [6, 18]),
    (3, 29, 44, 26, 1, [6, 22]),
    (4, 33, 64, 18, 2, [6, 26]),
]


def _select_version(byte_len: int):
    # Byte mode overhead: 4-bit mode (0100) + 8-bit length + 8*N payload + 4-bit terminator
    for ver, size, data_cw, ec_pb, blocks, align in _VERSION_SPECS_M:
        max_bytes = data_cw - 2  # 4-bit mode + 8-bit len = 1.5 bytes -> conservative fit
        if byte_len <= max_bytes:
            return ver, size, data_cw, ec_pb, blocks, align
    raise ValueError(f"QR payload too long ({byte_len} bytes; max supported is 62 bytes).")


def _encode_data_codewords(payload_bytes: bytes, total_data_cw: int) -> list:
    bits = []

    def add_bits(val: int, width: int):
        for shift in range(width - 1, -1, -1):
            bits.append((val >> shift) & 1)

    add_bits(0b0100, 4)  # Byte mode indicator
    add_bits(len(payload_bytes), 8)
    for b in payload_bytes:
        add_bits(b, 8)

    cap_bits = total_data_cw * 8
    term_len = min(4, cap_bits - len(bits))
    add_bits(0, term_len)

    while len(bits) % 8 != 0:
        bits.append(0)

    cw = []
    for i in range(0, len(bits), 8):
        byte_val = 0
        for b in bits[i:i + 8]:
            byte_val = (byte_val << 1) | b
        cw.append(byte_val)

    pad_bytes = (0xEC, 0x11)
    p_idx = 0
    while len(cw) < total_data_cw:
        cw.append(pad_bytes[p_idx & 1])
        p_idx += 1
    return cw


def _build_codeword_stream(payload_bytes: bytes):
    ver, size, data_cw, ec_pb, blocks, align = _select_version(len(payload_bytes))
    data = _encode_data_codewords(payload_bytes, data_cw)

    # Split evenly for M level versions 1..4 (versions 1..3 have 1 block; v4 has 2 equal blocks of 32)
    block_size = data_cw // blocks
    data_blocks = [data[i * block_size:(i + 1) * block_size] for i in range(blocks)]
    ec_blocks = [_rs_remainder(blk, ec_pb) for blk in data_blocks]

    stream = []
    for i in range(block_size):
        for blk in data_blocks:
            stream.append(blk[i])
    for i in range(ec_pb):
        for ec in ec_blocks:
            stream.append(ec[i])
    return ver, size, align, stream


def _place_finder(grid, reserved, row, col):
    for dr in range(-1, 8):
        for dc in range(-1, 8):
            r, c = row + dr, col + dc
            if 0 <= r < len(grid) and 0 <= c < len(grid):
                reserved[r][c] = True
                if 0 <= dr <= 6 and 0 <= dc <= 6:
                    on_border = dr in (0, 6) or dc in (0, 6)
                    on_center = 2 <= dr <= 4 and 2 <= dc <= 4
                    grid[r][c] = 1 if (on_border or on_center) else 0
                else:
                    grid[r][c] = 0


def _place_alignment(grid, reserved, center_r, center_c):
    for dr in range(-2, 3):
        for dc in range(-2, 3):
            r, c = center_r + dr, center_c + dc
            reserved[r][c] = True
            grid[r][c] = 1 if (max(abs(dr), abs(dc)) != 1) else 0


def _reserve_format_areas(reserved, size):
    for i in range(9):
        if i != 6:
            reserved[8][i] = True
            reserved[i][8] = True
    for i in range(size - 8, size):
        reserved[8][i] = True
    for i in range(size - 7, size):
        reserved[i][8] = True


def _apply_format_info(grid, size, mask_id: int):
    # EC Level M indicator is 00 (0), concatenated with 3-bit mask_id -> 5-bit format data
    fmt_data = (0b00 << 3) | (mask_id & 0b111)
    bch = fmt_data << 10
    gen = 0b10100110111
    for bit_pos in range(14, 9, -1):
        if bch & (1 << bit_pos):
            bch ^= gen << (bit_pos - 10)
    fmt_bits = ((fmt_data << 10) | bch) ^ 0b101010000010010

    def bit(idx):
        return (fmt_bits >> idx) & 1

    # Around top-left finder
    tl_coords = [
        (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
        (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
    ]
    for i, (r, c) in enumerate(tl_coords):
        grid[r][c] = bit(14 - i)

    # Bottom-left & top-right
    bl_coords = [(size - 1 - i, 8) for i in range(7)]
    for i, (r, c) in enumerate(bl_coords):
        grid[r][c] = bit(14 - i)
    tr_coords = [(8, size - 8 + i) for i in range(8)]
    for i, (r, c) in enumerate(tr_coords):
        grid[r][c] = bit(7 - i)


def _mask_condition(mask_id: int, r: int, c: int) -> bool:
    if mask_id == 0:
        return (r + c) % 2 == 0
    if mask_id == 1:
        return r % 2 == 0
    if mask_id == 2:
        return c % 3 == 0
    if mask_id == 3:
        return (r + c) % 3 == 0
    if mask_id == 4:
        return ((r // 2) + (c // 3)) % 2 == 0
    if mask_id == 5:
        return ((r * c) % 2) + ((r * c) % 3) == 0
    if mask_id == 6:
        return (((r * c) % 2) + ((r * c) % 3)) % 2 == 0
    return (((r + c) % 2) + ((r * c) % 3)) % 2 == 0


def _penalty_score(grid) -> int:
    n = len(grid)
    score = 0
    # Rule 1: 5+ consecutive same-color modules
    for r in range(n):
        run = 1
        for c in range(1, n):
            if grid[r][c] == grid[r][c - 1]:
                run += 1
            else:
                if run >= 5:
                    score += 3 + (run - 5)
                run = 1
        if run >= 5:
            score += 3 + (run - 5)
    for c in range(n):
        run = 1
        for r in range(1, n):
            if grid[r][c] == grid[r - 1][c]:
                run += 1
            else:
                if run >= 5:
                    score += 3 + (run - 5)
                run = 1
        if run >= 5:
            score += 3 + (run - 5)
    # Rule 2: 2x2 same-color blocks
    for r in range(n - 1):
        for c in range(n - 1):
            v = grid[r][c]
            if v == grid[r][c + 1] == grid[r + 1][c] == grid[r + 1][c + 1]:
                score += 3
    # Rule 3: Finder-like patterns
    p1 = [1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0]
    p2 = [0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1]
    for r in range(n):
        row = grid[r]
        for c in range(n - 10):
            seg = row[c:c + 11]
            if seg == p1 or seg == p2:
                score += 40
    for c in range(n):
        for r in range(n - 10):
            seg = [grid[r + k][c] for k in range(11)]
            if seg == p1 or seg == p2:
                score += 40
    # Rule 4: Dark proportion
    dark = sum(sum(row) for row in grid)
    pct = (dark * 100) / (n * n)
    score += int(min(abs(pct - 50) // 5, 10) * 10)
    return score


def build_qr_matrix(payload: str) -> list:
    raw_bytes = str(payload or '').encode('utf-8')
    ver, size, align, stream = _build_codeword_stream(raw_bytes)

    base = [[0] * size for _ in range(size)]
    reserved = [[False] * size for _ in range(size)]

    _place_finder(base, reserved, 0, 0)
    _place_finder(base, reserved, 0, size - 7)
    _place_finder(base, reserved, size - 7, 0)

    # Alignment patterns
    for r_c in align:
        for c_c in align:
            if not reserved[r_c][c_c]:
                _place_alignment(base, reserved, r_c, c_c)

    # Timing patterns
    for i in range(8, size - 8):
        bit_val = 1 if i % 2 == 0 else 0
        if not reserved[6][i]:
            base[6][i] = bit_val
            reserved[6][i] = True
        if not reserved[i][6]:
            base[i][6] = bit_val
            reserved[i][6] = True

    # Dark module
    base[4 * ver + 9][8] = 1
    reserved[4 * ver + 9][8] = True

    _reserve_format_areas(reserved, size)

    # Bit stream including remainder bits (v1:0, v2..4:7)
    data_bits = []
    for cw in stream:
        for s in range(7, -1, -1):
            data_bits.append((cw >> s) & 1)
    rem_bits = 7 if ver >= 2 else 0
    data_bits.extend([0] * rem_bits)

    bit_idx = 0
    col = size - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for dc in (0, -1):
                c = col + dc
                if not reserved[r][c]:
                    val = data_bits[bit_idx] if bit_idx < len(data_bits) else 0
                    base[r][c] = val
                    bit_idx += 1
        upward = not upward
        col -= 2

    best_grid = None
    best_score = None
    for mask_id in range(8):
        cand = [list(row) for row in base]
        for r in range(size):
            for c in range(size):
                if not reserved[r][c] and _mask_condition(mask_id, r, c):
                    cand[r][c] ^= 1
        _apply_format_info(cand, size, mask_id)
        sc = _penalty_score(cand)
        if best_score is None or sc < best_score:
            best_score = sc
            best_grid = cand

    return best_grid


def generate_qr_svg(payload: str, box_size: int = 200) -> str:
    """Returns a self-contained crisp scannable QR Code SVG markup string."""
    matrix = build_qr_matrix(payload)
    n = len(matrix)
    quiet = 2
    total = n + quiet * 2
    rects = []
    for r in range(n):
        for c in range(n):
            if matrix[r][c]:
                rects.append(f'<rect x="{c + quiet}" y="{r + quiet}" width="1" height="1" fill="#111"/>')
    title_safe = _html_escape(str(payload)[:48])
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total} {total}" '
        f'width="{box_size}" height="{box_size}" role="img" aria-label="Attendance QR Code">'
        f'<title>{title_safe}</title>'
        f'<rect width="{total}" height="{total}" fill="#ffffff"/>'
        f'{"".join(rects)}'
        f'</svg>'
    )
