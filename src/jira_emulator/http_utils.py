"""Small HTTP header helpers shared by the REST and web surfaces."""


def disposition_filename(filename: str) -> str:
    """Quote a filename for a Content-Disposition header value."""
    return filename.replace("\\", "\\\\").replace('"', '\\"').replace("\r", " ").replace("\n", " ")
