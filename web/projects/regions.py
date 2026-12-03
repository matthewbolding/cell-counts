"""
regions.py — each sample's region of interest: the tissue to count in.

Before a sample is segmented, someone paints its region on the SNAP image
(Region mode in the review screen, a mask brush). Its CCK and CHR are the same
field of view, so the one region covers all three channels. Until it exists the
sample's images wait (ImageStatus.NEEDS_REGION) and the Samples list marks the
sample.

The mask is a 1-bit PNG at 1/scale of the SNAP image: scale is the smallest
power of two that brings the long side to MAX_MASK_SIDE or less, so 4 image
pixels per mask pixel on a typical 5000 px image, finer than any brush. A cell
is inside when its centre is. Unedited model cells outside are filtered as
"outside region" right after segmentation, and again whenever the region is
saved, so redrawing a region never needs another segmentation. Cells a person
drew, rescanned or decided on are never touched.
"""

from __future__ import annotations

import io

import numpy as np
from django.db import transaction
from django.db.models import Q
from PIL import Image as PILImage
from skimage.measure import approximate_polygon, find_contours

from projects.models import Cell, CellStatus, Image, ImageStatus, Region, Sample

MAX_MASK_SIDE = 2048
MAX_PNG_BYTES = 8 * 1024 * 1024
REASON = "outside region"


def mask_size(width: int, height: int) -> tuple[int, int, int]:
    """(scale, mask width, mask height) for a width x height SNAP image."""
    scale = 1
    while max(width, height) > MAX_MASK_SIDE * scale:
        scale *= 2
    return scale, -(-width // scale), -(-height // scale)


def decode(png: bytes, size: tuple[int, int]) -> np.ndarray:
    """A painted mask (rows x cols of booleans) from PNG bytes: painted means
    opaque, or white when the PNG has no transparency. Raises ValueError with a
    message for people."""
    if len(png) > MAX_PNG_BYTES:
        raise ValueError("That region is too large to save.")
    try:
        with PILImage.open(io.BytesIO(png)) as img:
            if img.format != "PNG":
                raise ValueError("The region must be a PNG image.")
            if img.size != size:  # checked before decoding any pixels
                raise ValueError(f"The region is {img.size[0]}×{img.size[1]} but should be {size[0]}×{size[1]}.")
            if img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info:
                plane = np.asarray(img.convert("RGBA"))[..., 3]
            else:
                plane = np.asarray(img.convert("L"))
    except (OSError, SyntaxError) as exc:  # what PIL raises for a broken file
        raise ValueError("The region couldn't be read.") from exc
    return plane >= 128


def encode(mask: np.ndarray) -> bytes:
    buf = io.BytesIO()
    PILImage.fromarray(mask.astype(bool)).save(buf, format="PNG", optimize=True)  # mode "1"
    return buf.getvalue()


def load(region: Region) -> np.ndarray:
    with PILImage.open(io.BytesIO(bytes(region.mask))) as img:
        return np.asarray(img.convert("L")) >= 128


def outline(region: Region) -> list:
    """The region's edge as polygons ([[x, y], ...] rings in image pixels), for
    the review screen to draw at any zoom."""
    mask = load(region)
    rings = []
    for contour in find_contours(np.pad(mask, 1).astype(np.uint8), 0.5):
        ring = approximate_polygon(contour, tolerance=0.5)
        if len(ring) < 4:
            continue
        # Mask pixel i covers image pixels [i*scale, (i+1)*scale); the padding adds one.
        ys = np.clip((ring[:, 0] - 0.5) * region.scale, 0, region.height)
        xs = np.clip((ring[:, 1] - 0.5) * region.scale, 0, region.width)
        rings.append([[round(float(x), 1), round(float(y), 1)] for x, y in zip(xs, ys, strict=True)])
    return rings


def current(sample: Sample) -> Region | None:
    """The sample's region, if it still fits its SNAP image (a SNAP replaced by a
    file of another size needs a new one)."""
    region = Region.objects.filter(sample=sample).first()
    if region is None:
        return None
    snap = sample.images.filter(channel="SNAP").only("width", "height").first()
    if snap and snap.width and snap.height and (snap.width, snap.height) != (region.width, region.height):
        return None
    return region


def inside(region: Region, mask: np.ndarray, image: Image, points) -> np.ndarray:
    """Which (x, y) points of `image`, any channel of the sample, are in the region."""
    pts = np.asarray(points, dtype=float).reshape(-1, 2)
    # The channels of a sample share one field of view; scale in case their sizes differ.
    fx = region.width / image.width if image.width else 1.0
    fy = region.height / image.height if image.height else 1.0
    cols = np.clip((pts[:, 0] * fx // region.scale).astype(int), 0, mask.shape[1] - 1)
    rows = np.clip((pts[:, 1] * fy // region.scale).astype(int), 0, mask.shape[0] - 1)
    return mask[rows, cols]


def outside_ids(region: Region | None, image: Image) -> set[int]:
    """The cell_ids of the image's filtered cells that lie outside the region.
    Decided by position: background detections are mostly filtered as dim, small
    or round before the region is looked at, so their reason doesn't say."""
    if region is None:
        return set()
    rows = list(image.cells.filter(status=CellStatus.FILTERED).values_list("cell_id", "centroid_x", "centroid_y"))
    flags = inside(region, load(region), image, [(x, y) for _, x, y in rows])
    return {cid for (cid, _, _), ok in zip(rows, flags, strict=True) if not ok}


def filter_new_cells(cells: list[dict], image: Image) -> tuple[int, int | None]:
    """Filter freshly segmented cells (dicts, not saved yet) that are outside the
    sample's region. Returns (how many, the region version used, or None)."""
    region = current(image.sample)
    if region is None:
        return 0, None
    kept = [c for c in cells if c["status"] == "kept"]
    if not kept:
        return 0, region.version
    flags = inside(region, load(region), image, [c["centroid"] for c in kept])
    n = 0
    for cell, ok in zip(kept, flags, strict=True):
        if not ok:
            cell["status"], cell["filter_reason"] = "filtered", REASON
            n += 1
    return n, region.version


def apply(region: Region) -> dict[str, int]:
    """Re-filter every finished image of the region's sample: unedited model
    cells outside it are filtered, those back inside restored. Returns {image
    id: new cells_version} for the images that changed."""
    mask = load(region)
    changed: dict[str, int] = {}
    for image_id in region.sample.images.filter(status=ImageStatus.DONE).values_list("id", flat=True):
        with transaction.atomic():
            image = Image.objects.select_for_update().get(pk=image_id)
            if image.status != ImageStatus.DONE:
                continue
            cells = list(image.cells.filter(edited=False, source="model")
                         .filter(Q(status=CellStatus.KEPT) | Q(filter_reason=REASON))
                         .values_list("id", "centroid_x", "centroid_y", "status"))
            if not cells:
                continue
            flags = inside(region, mask, image, [(x, y) for _, x, y, _ in cells])
            outside = [pk for (pk, _, _, status), ok in zip(cells, flags, strict=True)
                       if not ok and status == CellStatus.KEPT]
            back = [pk for (pk, _, _, status), ok in zip(cells, flags, strict=True)
                    if ok and status == CellStatus.FILTERED]
            if outside:
                Cell.objects.filter(pk__in=outside).update(status=CellStatus.FILTERED, filter_reason=REASON)
            if back:
                Cell.objects.filter(pk__in=back).update(status=CellStatus.KEPT, filter_reason="")
            if outside or back:
                image.cells_version += 1
                image.save(update_fields=["cells_version", "updated_at"])
                changed[str(image.id)] = image.cells_version
    return changed


def queue_waiting(sample: Sample, user) -> list[str]:
    """Start processing the sample's images that were waiting for its region."""
    from processing import queue

    return [str(image.id) for image in sample.images.filter(status=ImageStatus.NEEDS_REGION)
            if queue.enqueue_segmentation(image, user) is not None]


def current_versions(project) -> dict[str, int]:
    """{sample id: region version} for the project's samples whose region still
    fits their SNAP image."""
    snaps = {sid: (w, h) for sid, w, h in Image.objects.filter(project=project, channel="SNAP")
             .values_list("sample_id", "width", "height")}
    versions = {}
    for sid, version, width, height in Region.objects.filter(sample__project=project).values_list(
            "sample_id", "version", "width", "height"):
        w, h = snaps.get(sid, (None, None))
        if not (w and h) or (w, h) == (width, height):
            versions[str(sid)] = version
    return versions
