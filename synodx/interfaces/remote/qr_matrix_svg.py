"""ISO/IEC 18004 字节模式、纠错等级 L、版本 1 至 10 的矩阵与 SVG/终端渲染。"""

_VERSIONS = (
    (19, 7, 1, 19, 0, 0, ()), (34, 10, 1, 34, 0, 0, (6, 18)),
    (55, 15, 1, 55, 0, 0, (6, 22)), (80, 20, 1, 80, 0, 0, (6, 26)),
    (108, 26, 1, 108, 0, 0, (6, 30)), (136, 18, 2, 68, 0, 0, (6, 34)),
    (156, 20, 2, 78, 0, 0, (6, 22, 38)), (194, 24, 2, 97, 0, 0, (6, 24, 42)),
    (232, 30, 2, 116, 0, 0, (6, 26, 46)), (274, 18, 2, 68, 2, 69, (6, 28, 50)),
)
_CAPS = (17, 32, 53, 78, 106, 134, 154, 192, 230, 271)
_FORMAT_BITS = 0x77C4
_HALVES = {(True, True): "█", (True, False): "▀", (False, True): "▄", (False, False): " "}


def _gf_tables() -> tuple[list[int], list[int]]:
    exp = [0] * 512
    log = [0] * 256
    value = 1
    for i in range(255):
        exp[i] = value
        log[value] = i
        value = (value << 1) ^ (0x11D if value & 0x80 else 0)
    exp[255:] = exp[:255] + exp[:2]
    return exp, log


_EXP, _LOG = _gf_tables()


def _gf_mul(left: int, right: int) -> int:
    if left == 0 or right == 0:
        return 0
    return _EXP[_LOG[left] + _LOG[right]]


def _rs_generator(length: int) -> list[int]:
    poly = [1]
    root = 1
    for _ in range(length):
        nxt = [0] * (len(poly) + 1)
        for index, coef in enumerate(poly):
            nxt[index] ^= coef
            nxt[index + 1] ^= _gf_mul(coef, root)
        poly = nxt
        root = _gf_mul(root, 2)
    return poly


def _rs_remainder(data: list[int], ec_len: int) -> list[int]:
    gen = _rs_generator(ec_len)
    acc = [0] * ec_len
    for byte in data:
        factor = byte ^ acc.pop(0)
        acc.append(0)
        for index in range(ec_len):
            acc[index] ^= _gf_mul(gen[index + 1], factor)
    return acc


def _push_bits(bits: list[int], value: int, count: int) -> None:
    for shift in range(count - 1, -1, -1):
        bits.append((value >> shift) & 1)


def _data_codewords(raw: bytes, version: int) -> list[int]:
    total = _VERSIONS[version - 1][0]
    bits: list[int] = []
    _push_bits(bits, 0b0100, 4)
    _push_bits(bits, len(raw), 16 if version == 10 else 8)
    for byte in raw:
        _push_bits(bits, byte, 8)
    _push_bits(bits, 0, min(4, total * 8 - len(bits)))
    _push_bits(bits, 0, (-len(bits)) % 8)
    words = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
    words.extend(0xEC if i % 2 == 0 else 0x11 for i in range(total - len(words)))
    return words


def _interleaved(words: list[int], version: int) -> list[int]:
    _total, ec_len, n1, d1, n2, d2, _centers = _VERSIONS[version - 1]
    blocks: list[list[int]] = []
    offset = 0
    for count, length in ((n1, d1), (n2, d2)):
        for _ in range(count):
            blocks.append(words[offset:offset + length])
            offset += length
    ec_blocks = [_rs_remainder(block, ec_len) for block in blocks]
    merged: list[int] = []
    for index in range(max(len(block) for block in blocks)):
        for block in blocks:
            if index < len(block):
                merged.append(block[index])
    for index in range(ec_len):
        for block in ec_blocks:
            merged.append(block[index])
    return merged


def _mark_finder(modules: list[list[bool]], func: list[list[bool]]) -> None:
    size = len(modules)
    for top, left in ((0, 0), (0, size - 7), (size - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                row, col = top + dr, left + dc
                if row < 0 or col < 0 or row >= size or col >= size:
                    continue
                on_ring = dr in (0, 6) or dc in (0, 6)
                in_core = 2 <= dr <= 4 and 2 <= dc <= 4
                inside = dr not in (-1, 7) and dc not in (-1, 7)
                modules[row][col] = inside and (on_ring or in_core)
                func[row][col] = True


def _mark_align(modules: list[list[bool]], func: list[list[bool]], centers: tuple[int, ...]) -> None:
    for center_r in centers:
        for center_c in centers:
            span_r = range(center_r - 2, center_r + 3)
            span_c = range(center_c - 2, center_c + 3)
            if any(func[row][col] for row in span_r for col in span_c):
                continue
            for row in span_r:
                for col in span_c:
                    dist = max(abs(row - center_r), abs(col - center_c))
                    modules[row][col] = dist != 1
                    func[row][col] = True


def _mark_timing_and_reserves(modules: list[list[bool]], func: list[list[bool]], version: int) -> None:
    size = len(modules)
    for index in range(size):
        if not func[6][index]:
            modules[6][index] = index % 2 == 0
            func[6][index] = True
        if not func[index][6]:
            modules[index][6] = index % 2 == 0
            func[index][6] = True
    modules[4 * version + 9][8] = True
    func[4 * version + 9][8] = True
    for index in range(9):
        func[index][8] = True
        func[8][index] = True
    for index in range(8):
        func[8][size - 1 - index] = True
        func[size - 1 - index][8] = True
    if version < 7:
        return
    for row in range(6):
        for col in range(3):
            func[row][size - 11 + col] = True
            func[size - 11 + col][row] = True


def _place_data(modules: list[list[bool]], func: list[list[bool]], codewords: list[int], version: int) -> None:
    bits: list[int] = []
    for word in codewords:
        _push_bits(bits, word, 8)
    if 2 <= version <= 6:
        bits.extend([0, 0, 0, 0, 0, 0, 0])
    size = len(modules)
    index = 0
    col = size - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for row in rows:
            for c in (col, col - 1):
                if func[row][c]:
                    continue
                if index >= len(bits):
                    raise ValueError("qr_bit_count")
                dark = bool(bits[index])
                if (row + c) % 2 == 0:
                    dark = not dark
                modules[row][c] = dark
                index += 1
        upward = not upward
        col -= 2
    if index != len(bits):
        raise ValueError("qr_bit_count")


def _write_format(modules: list[list[bool]]) -> None:
    size = len(modules)
    bits = _FORMAT_BITS
    spots = [(i, 8) for i in range(6)] + [(7, 8), (8, 8), (8, 7)]
    spots += [(8, 14 - i) for i in range(9, 15)]
    for i, (row, col) in enumerate(spots):
        modules[row][col] = bool((bits >> i) & 1)
    for i in range(8):
        modules[8][size - 1 - i] = bool((bits >> i) & 1)
    for i in range(8, 15):
        modules[size - 15 + i][8] = bool((bits >> i) & 1)


def _write_version(modules: list[list[bool]], version: int) -> None:
    if version < 7:
        return
    rem = version
    for _ in range(12):
        rem = (rem << 1) ^ (0x1F25 if (rem >> 11) & 1 else 0)
    bits = (version << 12) | (rem & 0xFFF)
    size = len(modules)
    for i in range(18):
        dark = bool((bits >> i) & 1)
        col = size - 11 + (i % 3)
        row = i // 3
        modules[row][col] = dark
        modules[col][row] = dark


def _build_matrix(version: int, codewords: list[int]) -> list[list[bool]]:
    size = 17 + 4 * version
    modules = [[False] * size for _ in range(size)]
    func = [[False] * size for _ in range(size)]
    _mark_finder(modules, func)
    _mark_align(modules, func, _VERSIONS[version - 1][6])
    _mark_timing_and_reserves(modules, func, version)
    _place_data(modules, func, codewords, version)
    _write_format(modules)
    _write_version(modules, version)
    return modules


def encode_qr_matrix(text: str) -> list[list[bool]]:
    if not isinstance(text, str) or text == "":
        raise ValueError("qr_payload_empty")
    raw = text.encode("utf-8")
    if len(raw) > _CAPS[-1]:
        raise ValueError("qr_payload_too_large")
    version = 1
    for cap in _CAPS:
        if len(raw) <= cap:
            break
        version += 1
    words = _data_codewords(raw, version)
    return _build_matrix(version, _interleaved(words, version))


def render_qr_svg(text: str, *, border: int = 4, scale: int = 6) -> str:
    matrix = encode_qr_matrix(text)
    if border < 0 or scale < 1:
        raise ValueError("qr_render_bounds")
    dim = len(matrix) + border * 2
    parts = [
        f"M{col + border},{row + border}h1v1h-1z"
        for row, line in enumerate(matrix)
        for col, dark in enumerate(line)
        if dark
    ]
    path = "".join(parts)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {dim} {dim}" '
        f'width="{dim * scale}" height="{dim * scale}" shape-rendering="crispEdges" '
        f'role="img" aria-label="Device pairing QR code">'
        f'<rect width="{dim}" height="{dim}" fill="#ffffff"/>'
        f'<path fill="#000000" d="{path}"/></svg>'
    )


def _sample(matrix: list[list[bool]], y: int, x: int, border: int) -> bool:
    row, col = y - border, x - border
    size = len(matrix)
    if row < 0 or col < 0 or row >= size or col >= size:
        return False
    return matrix[row][col]


def render_qr_ansi(text: str, *, border: int = 2) -> str:
    matrix = encode_qr_matrix(text)
    if border < 0:
        raise ValueError("qr_render_bounds")
    dim = len(matrix) + border * 2
    lines: list[str] = []
    for y in range(0, dim, 2):
        row_chars: list[str] = []
        for x in range(dim):
            top = _sample(matrix, y, x, border)
            bot = _sample(matrix, y + 1, x, border) if y + 1 < dim else False
            row_chars.append(_HALVES[top, bot])
        lines.append("".join(row_chars))
    return "\n".join(lines)
