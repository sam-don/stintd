"""Read protobuf messages without their definition, by field number."""


def _number(data, position):
    result = shift = 0
    while True:
        if position >= len(data) or shift > 63:
            raise ValueError("damaged protobuf data")
        byte = data[position]
        position += 1
        result |= (byte & 0x7F) << shift
        if byte < 0x80:
            return result, position
        shift += 7


def fields(data):
    """Return {field number: [values]}. A value is a whole number or bytes."""
    found, position = {}, 0
    while position < len(data):
        key, position = _number(data, position)
        kind = key & 7
        if kind == 0:
            value, position = _number(data, position)
        else:
            if kind == 2:
                size, position = _number(data, position)
            elif kind in (1, 5):
                size = 8 if kind == 1 else 4
            else:
                raise ValueError("damaged protobuf data")
            value = data[position : position + size]
            position += size
            if len(value) != size:
                raise ValueError("damaged protobuf data")
        found.setdefault(key >> 3, []).append(value)
    return found


def message(found, number):
    """The last value of a field as bytes, or empty bytes."""
    value = found.get(number, [b""])[-1]
    return value if isinstance(value, bytes) else b""


def whole(found, number):
    """The last value of a field as a whole number, or 0."""
    value = found.get(number, [0])[-1]
    return value if isinstance(value, int) else 0
