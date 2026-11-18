"""Find optional Matroska metadata referenced by a cached file header."""

# SeekHead references are relative to the Segment's payload. Only these
# elements may be skipped when absent; Info and Tracks are needed to decode.
_OPTIONAL_IDS = {0x1C53BB6B, 0x1254C367, 0x1043A770, 0x1941A469}


def _vint(data: bytes, pos: int, *, identifier: bool = False) -> tuple[int, int]:
    first = data[pos]
    if not first:
        raise ValueError("Invalid EBML integer")
    width = 9 - first.bit_length()
    end = pos + width
    if end > len(data):
        raise ValueError("Truncated EBML integer")
    value = int.from_bytes(data[pos:end], "big")
    if not identifier:
        value &= (1 << (7 * width)) - 1
    return value, end


def _element(data: bytes, pos: int) -> tuple[int, int, int]:
    identifier, pos = _vint(data, pos, identifier=True)
    size, payload = _vint(data, pos)
    return identifier, payload, payload + size


def optional_metadata_offsets(header: bytes) -> frozenset[int]:
    """Read SeekHeads before the first Cluster, using only a verified prefix.

    Incomplete or non-Matroska headers simply yield no (or fewer) offsets.
    Never search arbitrary video bytes for patterns that resemble EBML.
    """
    offsets: set[int] = set()
    try:
        identifier, _, end = _element(header, 0)
        if identifier != 0x1A45DFA3:  # EBML header
            return frozenset()
        identifier, segment, _ = _element(header, end)
        if identifier != 0x18538067:
            return frozenset()
        pos = segment
        while pos < len(header):
            identifier, payload, end = _element(header, pos)
            if identifier == 0x1F43B675 or end > len(header):  # Cluster
                break
            if identifier == 0x114D9B74:  # SeekHead
                entry = payload
                while entry < end:
                    entry_id, fields, entry_end = _element(header, entry)
                    if entry_end > end:
                        raise ValueError("Seek entry exceeds SeekHead")
                    if entry_id == 0x4DBB:  # Seek
                        target = relative = None
                        while fields < entry_end:
                            field_id, value, field_end = _element(header, fields)
                            if field_end > entry_end:
                                raise ValueError("Seek field exceeds entry")
                            if field_id == 0x53AB:  # SeekID
                                target = int.from_bytes(header[value:field_end], "big")
                            elif field_id == 0x53AC:  # SeekPosition
                                relative = int.from_bytes(header[value:field_end], "big")
                            fields = field_end
                        if target in _OPTIONAL_IDS and relative is not None:
                            offsets.add(segment + relative)
                    entry = entry_end
            pos = end
    except (IndexError, ValueError):
        pass
    return frozenset(offsets)
