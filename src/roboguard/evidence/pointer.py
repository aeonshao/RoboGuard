"""RFC 6901 JSON pointers: the locator format of every EvidenceRef."""


def pointer(*parts: str | int) -> str:
    """Pointer from path parts, e.g. pointer("content", "robot", "model")."""
    return "".join("/" + str(p).replace("~", "~0").replace("/", "~1") for p in parts)


_MISSING = object()


def resolve(document: object, ptr: str) -> tuple[bool, object]:
    """(found, value) for an RFC 6901 pointer into nested dicts/lists. "" is the root."""
    if ptr == "":
        return True, document
    if not ptr.startswith("/"):
        return False, None
    node = document
    for raw in ptr[1:].split("/"):
        part = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict):
            node = node.get(part, _MISSING)
        elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
            node = node[int(part)]
        else:
            return False, None
        if node is _MISSING:
            return False, None
    return True, node
