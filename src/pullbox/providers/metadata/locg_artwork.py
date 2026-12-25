"""Bounded, non-secret artwork diagnostics. Never retain URLs or provider text."""

from __future__ import annotations

from contextvars import ContextVar
from typing import TYPE_CHECKING, Literal
from xml.etree.ElementTree import ParseError

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException
from pydantic import BaseModel, ConfigDict, Field

from pullbox.core.metadata_proxy import DirectLocg, TrawlRoute

if TYPE_CHECKING:
    import httpx

    from pullbox.core.metadata_proxy import LocgRoute


artwork_target: ContextVar[tuple[int | None, int | None]] = ContextVar(
    "artwork_target", default=(None, None)
)

type RouteLabel = Literal["Direct", "Metadata proxy", "TRAWL", "Upstream proxy", "Unavailable"]
type ArtworkKind = Literal["Cover", "Thumbnail", "Character portrait", "Creator portrait"]


def route_label(route: LocgRoute) -> RouteLabel:
    if isinstance(route, DirectLocg):
        return "Direct"
    if isinstance(route, TrawlRoute):
        return "Upstream proxy" if route.proxied else "TRAWL"
    return "Metadata proxy"


class ArtworkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: ArtworkKind
    image_id: int = Field(gt=0, lt=10**18)
    attempt: int = Field(default=1, ge=1, le=3)
    exhausted: bool = False
    series_id: int | None = Field(default=None, gt=0)
    issue_id: int | None = Field(default=None, gt=0)
    route: RouteLabel
    result: Literal[
        "Saved response",
        "Missing image",
        "Access denied",
        "Rate limited",
        "Service unavailable",
        "Request failed",
        "Invalid image",
    ]


async def missing_key(response: httpx.Response) -> bool:
    """An opaque 403 is never absence. Require an S3 error for this exact object."""
    if (
        response.headers.get("content-type", "").split(";")[0].strip().lower()
        not in {"application/xml", "text/xml"}
        or response.headers.get("content-encoding", "identity") != "identity"
        or not response.url.path.startswith("/comicgeeks/")
    ):
        return False
    payload = bytearray()
    async for part in response.aiter_bytes(chunk_size=4096):
        if len(payload) + len(part) > 8192:
            return False
        payload.extend(part)
    try:
        root = ElementTree.fromstring(payload.decode("utf-8"), forbid_dtd=True)
    except (ParseError, DefusedXmlException, ValueError, LookupError):
        return False
    return (
        root.tag == "Error"
        and len(root.findall("Code")) == len(root.findall("Key")) == 1
        and root.findtext("Code") == "NoSuchKey"
        and root.findtext("Key") == response.url.path.removeprefix("/comicgeeks/")
    )
