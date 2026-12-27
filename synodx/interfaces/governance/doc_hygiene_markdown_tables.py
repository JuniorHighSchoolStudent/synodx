"""L6 markdown fenced-line, table-cell and doc size limit checks."""
from synodx.interfaces.governance.doc_hygiene_policy import _ATX_HEADING_LINE_RE, _FENCE_CLOSE_RE, _FENCE_OPEN_RE, _SEPARATOR_CELL_RE, _path_cmp_key


def _markdown_lines(text):
    return text.replace("\r\n", "\n").replace("\r", "\n").splitlines()


def _unfenced_lines(text):
    fence = None
    for line_no, line in enumerate(_markdown_lines(text), 1):
        if fence is not None:
            close = _FENCE_CLOSE_RE.match(line)
            if (close is not None and close.group(1)[0] == fence[0]
                    and len(close.group(1)) >= len(fence)):
                fence = None
            continue
        opening = _FENCE_OPEN_RE.match(line)
        if opening is not None:
            marker = opening.group(2)
            if marker[0] == "`" and "`" in opening.group(3):
                yield line_no, line
                continue
            fence = marker
            continue
        yield line_no, line


def _strip_outer_pipes(line):
    text = line.strip()
    if text.startswith("|"):
        text = text[1:]
    if text.endswith("|"):
        backslashes, index = 0, len(text) - 2
        while index >= 0 and text[index] == "\\":
            backslashes += 1
            index -= 1
        if backslashes % 2 == 0:
            text = text[:-1]
    return text


def _has_outer_pipes(line):
    text = line.strip()
    if len(text) < 2 or not text.startswith("|") or not text.endswith("|"):
        return False
    backslashes, index = 0, len(text) - 2
    while index >= 0 and text[index] == "\\":
        backslashes += 1
        index -= 1
    return backslashes % 2 == 0


def _code_span_end(content, start, run_length):
    index, length = start, len(content)
    while index < length:
        if content[index] != "`":
            index += 1
            continue
        end = index
        while end < length and content[end] == "`":
            end += 1
        if end - index == run_length:
            return end
        index = end
    return None


def _split_table_cells(content):
    cells, buffer, index, length = [], [], 0, len(content)
    while index < length:
        char = content[index]
        if char == "`":
            end = index
            while end < length and content[end] == "`":
                end += 1
            close_end = _code_span_end(content, end, end - index)
            if close_end is None:
                buffer.append(content[index:end])
                index = end
            else:
                buffer.append(content[index:close_end])
                index = close_end
            continue
        if char == "\\":
            end = index
            while end < length and content[end] == "\\":
                end += 1
            run = end - index
            if end < length and content[end] == "|":
                buffer.append(content[index:end])
                if run % 2 == 1:
                    buffer.append("|")
                    index = end + 1
                else:
                    index = end
                continue
            if end < length and content[end] == "`":
                if run % 2 == 1:
                    buffer.append(content[index:end + 1])
                    index = end + 1
                else:
                    buffer.append(content[index:end])
                    index = end
                continue
            buffer.append(content[index:end])
            index = end
            continue
        if char == "|":
            cells.append("".join(buffer).strip())
            buffer = []
            index += 1
            continue
        buffer.append(char)
        index += 1
    cells.append("".join(buffer).strip())
    return cells


def _table_cells(line):
    return _split_table_cells(_strip_outer_pipes(line))


def _is_separator_row(line, expected_cells):
    cells = _table_cells(line)
    return (len(cells) == expected_cells
            and all(_SEPARATOR_CELL_RE.match(cell.strip()) for cell in cells))


def _table_row_blocks(text):
    blocks, current, fence = [], [], None
    for line_no, line in enumerate(_markdown_lines(text), 1):
        if fence is not None:
            close = _FENCE_CLOSE_RE.match(line)
            if (close is not None and close.group(1)[0] == fence[0]
                    and len(close.group(1)) >= len(fence)):
                fence = None
                if current:
                    blocks.append(current)
                    current = []
            continue
        opening = _FENCE_OPEN_RE.match(line)
        if (opening is not None
                and not (opening.group(2)[0] == "`" and "`" in opening.group(3))):
            if current:
                blocks.append(current)
                current = []
            fence = opening.group(2)
            continue
        if _ATX_HEADING_LINE_RE.match(line):
            if current:
                blocks.append(current)
                current = []
            continue
        if line.strip() and "|" in line:
            current.append((line_no, line))
        elif current:
            blocks.append(current)
            current = []
    if current:
        blocks.append(current)
    return blocks


def _table_header_cells(block, index):
    if index + 1 >= len(block):
        return None
    header_line = block[index][1]
    separator_line = block[index + 1][1]
    header_cells = _table_cells(header_line)
    if not header_cells:
        return None
    if len(header_cells) == 1 and not (
            _has_outer_pipes(header_line)
            and _has_outer_pipes(separator_line)):
        return None
    if not _is_separator_row(separator_line, len(header_cells)):
        return None
    return header_cells


def _append_table_cell_violations(violations, path, line_no, cells, limit):
    for column, cell in enumerate(cells, 1):
        if len(cell) > limit:
            violations.append({
                "code": "doc_max_table_cell_chars_exceeded",
                "path": path, "line": line_no, "column": column,
                "actual": len(cell), "limit": limit,
            })


def _check_table_block(block, path, limit, violations):
    index = 0
    while index < len(block):
        header_cells = _table_header_cells(block, index)
        if header_cells is None:
            index += 1
            continue
        line_no = block[index][0]
        _append_table_cell_violations(
            violations, path, line_no, header_cells, limit)
        single_column = len(header_cells) == 1
        row_index = index + 2
        while row_index < len(block):
            if _table_header_cells(block, row_index) is not None:
                break
            data_line_no, data_line = block[row_index]
            if single_column and not _has_outer_pipes(data_line):
                break
            _append_table_cell_violations(
                violations, path, data_line_no, _table_cells(data_line), limit)
            row_index += 1
        index = row_index


def _check_table_cells(text, path, limit, violations):
    for block in _table_row_blocks(text):
        _check_table_block(block, path, limit, violations)


def _check_doc_size_limits(policy, texts, violations, *, size_limits=None):
    limits_map = (policy["doc_size_limits_by_path"]
                  if size_limits is None else size_limits)
    texts_by_key = {_path_cmp_key(key): val for key, val in texts.items()}
    for path, limits in limits_map.items():
        raw_text = texts_by_key.get(_path_cmp_key(path))
        if raw_text is None:
            continue
        text = raw_text.replace("\r\n", "\n")
        if "max_bytes" in limits:
            actual = len(text.encode("utf-8"))
            if actual > limits["max_bytes"]:
                violations.append({
                    "code": "doc_max_bytes_exceeded", "path": path,
                    "actual": actual, "limit": limits["max_bytes"],
                })
        lines = text.splitlines()
        if "max_line_chars" in limits:
            limit = limits["max_line_chars"]
            for line_no, line_text in enumerate(lines, 1):
                if len(line_text) > limit:
                    violations.append({
                        "code": "doc_max_line_chars_exceeded", "path": path,
                        "line": line_no, "actual": len(line_text), "limit": limit,
                    })
        if "max_table_cell_chars" in limits:
            _check_table_cells(text, path, limits["max_table_cell_chars"],
                               violations)
