"""字节模式 QR 矩阵、SVG 与终端半块渲染的合同测试。"""

import json
import unittest
import xml.etree.ElementTree as ET

from synodx.interfaces.remote.qr_matrix_svg import encode_qr_matrix, render_qr_ansi, render_qr_svg

_NS = "{http://www.w3.org/2000/svg}"
_FINDER = (
    "1111111",
    "1000001",
    "1011101",
    "1011101",
    "1011101",
    "1000001",
    "1111111",
)
_CAPS = (17, 32, 53, 78, 106, 134, 154, 192, 230, 271)
_CENTERS = {
    1: (),
    4: (6, 26),
    6: (6, 34),
    8: (6, 24, 42),
    10: (6, 28, 50),
}
_VERSION_BITS = {7: 0x07C94, 8: 0x085BC, 9: 0x09A99, 10: 0x0A4D3}
_HALVES = {(True, True): "█", (True, False): "▀", (False, True): "▄", (False, False): " "}


def _pairing_json() -> str:
    fields = {
        "role": "peer-device",
        "pool": "pool-alpha",
        "runtime": "runtime-a",
        "repo": "sample-repo",
        "nonce": "",
    }
    gap = 128 - len(json.dumps(fields, separators=(",", ":")))
    fields["nonce"] = "n" * gap
    text = json.dumps(fields, separators=(",", ":"))
    if len(text.encode("utf-8")) != 128:
        raise AssertionError(len(text.encode("utf-8")))
    return text


def _expected_version(nbytes: int) -> int:
    for version, cap in enumerate(_CAPS, start=1):
        if nbytes <= cap:
            return version
    raise AssertionError(nbytes)


def _finder_boxes(size: int) -> tuple[tuple[int, int, int, int], ...]:
    last = size - 1
    return (
        (0, 0, 6, 6),
        (0, size - 7, 6, last),
        (size - 7, 0, last, 6),
    )


def _hits_finder(size: int, row: int, col: int) -> bool:
    for r0, c0, r1, c1 in _finder_boxes(size):
        if row - 2 <= r1 and row + 2 >= r0 and col - 2 <= c1 and col + 2 >= c0:
            return True
    return False


def _on_alignment(centers: tuple[int, ...], size: int, row: int, col: int) -> bool:
    for cr in centers:
        for cc in centers:
            if _hits_finder(size, cr, cc):
                continue
            if max(abs(row - cr), abs(col - cc)) <= 2:
                return True
    return False


def _assert_finders(case: unittest.TestCase, matrix: list[list[bool]]) -> None:
    size = len(matrix)
    for top, left in ((0, 0), (0, size - 7), (size - 7, 0)):
        for row in range(7):
            for col in range(7):
                case.assertIs(matrix[top + row][left + col], _FINDER[row][col] == "1")


def _assert_separators(case: unittest.TestCase, matrix: list[list[bool]]) -> None:
    size = len(matrix)
    for index in range(8):
        case.assertIs(matrix[7][index], False)
        case.assertIs(matrix[index][7], False)
        case.assertIs(matrix[7][size - 8 + index], False)
        case.assertIs(matrix[index][size - 8], False)
        case.assertIs(matrix[size - 8][index], False)
        case.assertIs(matrix[size - 8 + index][7], False)


def _assert_timing(case: unittest.TestCase, matrix: list[list[bool]], centers: tuple[int, ...]) -> None:
    size = len(matrix)
    for index in range(8, size - 8):
        if not _on_alignment(centers, size, 6, index):
            case.assertIs(matrix[6][index], index % 2 == 0)
        if not _on_alignment(centers, size, index, 6):
            case.assertIs(matrix[index][6], index % 2 == 0)


def _assert_alignment(case: unittest.TestCase, matrix: list[list[bool]], centers: tuple[int, ...]) -> None:
    size = len(matrix)
    for cr in centers:
        for cc in centers:
            if _hits_finder(size, cr, cc):
                continue
            for row in range(cr - 2, cr + 3):
                for col in range(cc - 2, cc + 3):
                    dist = max(abs(row - cr), abs(col - cc))
                    case.assertIs(matrix[row][col], dist != 1)


def _assert_format(case: unittest.TestCase, matrix: list[list[bool]]) -> None:
    size = len(matrix)
    bits = 0x77C4
    spots = [(i, 8) for i in range(6)]
    spots += [(7, 8), (8, 8), (8, 7)]
    spots += [(8, 14 - i) for i in range(9, 15)]
    for index, (row, col) in enumerate(spots):
        case.assertIs(matrix[row][col], bool((bits >> index) & 1))
    for index in range(15):
        if index < 8:
            row, col = 8, size - 1 - index
        else:
            row, col = size - 15 + index, 8
        case.assertIs(matrix[row][col], bool((bits >> index) & 1))


def _assert_version(case: unittest.TestCase, matrix: list[list[bool]], version: int) -> None:
    if version < 7:
        return
    bits = _VERSION_BITS[version]
    size = len(matrix)
    for index in range(18):
        dark = bool((bits >> index) & 1)
        col = size - 11 + (index % 3)
        row = index // 3
        case.assertIs(matrix[row][col], dark)
        case.assertIs(matrix[col][row], dark)


def _assert_svg(case: unittest.TestCase, text: str) -> None:
    matrix = encode_qr_matrix(text)
    svg = render_qr_svg(text)
    case.assertNotIn("\n", svg)
    root = ET.fromstring(svg)
    dim = len(matrix) + 8
    case.assertEqual(root.tag, _NS + "svg")
    expected = {
        "viewBox": f"0 0 {dim} {dim}",
        "width": str(dim * 6),
        "height": str(dim * 6),
        "role": "img",
        "aria-label": "Device pairing QR code",
        "shape-rendering": "crispEdges",
    }
    for key, value in expected.items():
        case.assertEqual(root.attrib[key], value)
    rect = root.find(_NS + "rect")
    path = root.find(_NS + "path")
    case.assertIsNotNone(rect)
    case.assertIsNotNone(path)
    assert rect is not None and path is not None
    case.assertEqual(rect.attrib["fill"], "#ffffff")
    case.assertEqual(rect.attrib["width"], str(dim))
    case.assertEqual(rect.attrib["height"], str(dim))
    case.assertEqual(path.attrib["fill"], "#000000")
    drawn = [
        f"M{col + 4},{row + 4}h1v1h-1z"
        for row, line in enumerate(matrix)
        for col, dark in enumerate(line)
        if dark
    ]
    case.assertEqual(path.attrib["d"], "".join(drawn))


def _pixel(matrix: list[list[bool]], y: int, x: int, border: int) -> bool:
    row, col = y - border, x - border
    if row < 0 or col < 0 or row >= len(matrix) or col >= len(matrix):
        return False
    return matrix[row][col]


def _expected_ansi(matrix: list[list[bool]], border: int) -> str:
    dim = len(matrix) + border * 2
    lines: list[str] = []
    for y in range(0, dim, 2):
        chars: list[str] = []
        for x in range(dim):
            top = _pixel(matrix, y, x, border)
            bot = _pixel(matrix, y + 1, x, border) if y + 1 < dim else False
            chars.append(_HALVES[top, bot])
        lines.append("".join(chars))
    return "\n".join(lines)


def _check(case: unittest.TestCase, version: int, text: str) -> None:
    case.assertEqual(_expected_version(len(text.encode("utf-8"))), version)
    matrix = encode_qr_matrix(text)
    size = 17 + 4 * version
    case.assertEqual(len(matrix), size)
    case.assertTrue(all(len(row) == size for row in matrix))
    case.assertIs(matrix[4 * version + 9][8], True)
    centers = _CENTERS[version]
    _assert_finders(case, matrix)
    _assert_separators(case, matrix)
    _assert_timing(case, matrix, centers)
    _assert_alignment(case, matrix, centers)
    _assert_format(case, matrix)
    _assert_version(case, matrix, version)
    _assert_svg(case, text)
    rendered = render_qr_ansi(text)
    case.assertEqual(rendered, _expected_ansi(matrix, 2))
    case.assertTrue(rendered.strip(" \n"))
    case.assertEqual(len(rendered.split("\n")), (size + 4 + 1) // 2)


class QrMatrixSvgTests(unittest.TestCase):
    def test_rejects_empty_and_non_text(self) -> None:
        for bad in ("", None, b"peer-device", 0):
            with self.assertRaises(ValueError) as caught:
                encode_qr_matrix(bad)  # type: ignore[arg-type]
            self.assertEqual(str(caught.exception), "qr_payload_empty")

    def test_rejects_payload_over_271_bytes(self) -> None:
        for text in ("a" * 272, "字" * 91):
            with self.assertRaises(ValueError) as caught:
                encode_qr_matrix(text)
            self.assertEqual(str(caught.exception), "qr_payload_too_large")

    def test_capacity_edges_are_square_bool_matrices(self) -> None:
        for version, cap in enumerate(_CAPS, start=1):
            low = 1 if version == 1 else _CAPS[version - 2] + 1
            for count in (low, cap):
                matrix = encode_qr_matrix("b" * count)
                size = 17 + 4 * version
                self.assertEqual(len(matrix), size)
                cells = [cell for row in matrix for cell in row]
                self.assertEqual(len(cells), size * size)
                self.assertTrue(all(isinstance(cell, bool) for cell in cells))

    def test_v1_v4_and_v6_pairing_json(self) -> None:
        payload = _pairing_json()
        record = json.loads(payload)
        self.assertEqual(record["role"], "peer-device")
        self.assertEqual(record["pool"], "pool-alpha")
        self.assertEqual(record["runtime"], "runtime-a")
        self.assertEqual(record["repo"], "sample-repo")
        self.assertEqual(len(payload.encode("utf-8")), 128)
        _check(self, 1, "peer-device")
        _check(self, 4, "k" * 64)
        _check(self, 6, payload)

    def test_v8_and_v10_payload(self) -> None:
        _check(self, 8, "m" * 180)
        _check(self, 10, "p" * 260)

    def test_utf8_length_picks_version_and_v10_holds_271(self) -> None:
        self.assertEqual(len(encode_qr_matrix("中" * 5)), 21)
        self.assertEqual(len(encode_qr_matrix("中" * 6)), 25)
        self.assertEqual(len(encode_qr_matrix("c" * 271)), 57)

    def test_ansi_half_blocks_and_render_bounds(self) -> None:
        self.assertTrue(render_qr_ansi("peer-device", border=0).startswith("█▀▀▀▀▀█"))
        svg = render_qr_svg("peer-device", border=0, scale=1)
        root = ET.fromstring(svg)
        self.assertEqual(root.attrib["viewBox"], "0 0 21 21")
        self.assertEqual(root.attrib["width"], "21")
        with self.assertRaises(ValueError) as caught:
            render_qr_svg("", border=-1)
        self.assertEqual(str(caught.exception), "qr_payload_empty")
        with self.assertRaises(ValueError):
            render_qr_svg("peer-device", border=-1)
        with self.assertRaises(ValueError):
            render_qr_svg("peer-device", scale=0)
        with self.assertRaises(ValueError):
            render_qr_ansi("peer-device", border=-3)

    def test_matrix_is_stable_and_payload_sensitive(self) -> None:
        left = encode_qr_matrix("peer-device")
        self.assertEqual(left, encode_qr_matrix("peer-device"))
        self.assertNotEqual(left, encode_qr_matrix("peer-devicf"))
        ansi = render_qr_ansi("peer-device")
        self.assertEqual(ansi, render_qr_ansi("peer-device"))
        self.assertTrue(set(ansi) <= set("█▀▄ \n"))
