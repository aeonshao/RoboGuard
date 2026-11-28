"""RFC 6901 JSON pointers: the locator format of every EvidenceRef."""


def pointer(*parts: str | int) -> str:
    """Pointer from path parts, e.g. pointer("content", "robot", "model")."""
    return "".join("/" + str(p).replace("~", "~0").replace("/", "~1") for p in parts)
