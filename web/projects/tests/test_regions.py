"""Regions of interest: painted on SNAP before a sample is segmented, applied to
all three channels, and repainted without segmenting again."""

from __future__ import annotations

import io
from datetime import timedelta

import numpy as np
import pytest
import tifffile
from django.urls import reverse
from django.utils import timezone
from PIL import Image as PILImage

from processing.models import Job, JobKind
from processing.worker import Worker
from projects import regions
from projects.models import Cell, Image, ImageLock, ImageStatus, Membership, Project, Region, Role, Sample
from uploads.tests.helpers import TEST_CHUNK, paint_whole, upload

pytestmark = pytest.mark.django_db

SHAPE = (400, 600)  # rows, cols: masks are full size (scale 1)
LEFT = [(80 + 40 * (i % 4), 60 + 70 * (i // 4)) for i in range(16)]    # x < 260
RIGHT = [(360 + 40 * (i % 4), 60 + 70 * (i // 4)) for i in range(16)]  # x > 340


@pytest.fixture(autouse=True)
def small_chunks(settings):
    settings.CELLCOUNTS_UPLOAD_CHUNK_SIZE = TEST_CHUNK


@pytest.fixture
def project(user):
    return Project.objects.create(owner=user, name="Cohort A")


def tiff(centers, shape=SHAPE) -> bytes:
    """Bright round cells at the given (x, y) centres on a dark background."""
    img = np.full(shape, 50, dtype=np.uint16)
    yy, xx = np.mgrid[:shape[0], :shape[1]]
    for x, y in centers:
        img[(yy - y) ** 2 + (xx - x) ** 2 <= 8 ** 2] = 4000
    buf = io.BytesIO()
    tifffile.imwrite(buf, img)
    return buf.getvalue()


def png(mask: np.ndarray) -> bytes:
    """A mask as the browser sends it: painted pixels opaque white, the rest transparent."""
    rgba = np.zeros((*mask.shape, 4), dtype=np.uint8)
    rgba[mask] = 255
    buf = io.BytesIO()
    PILImage.fromarray(rgba, "RGBA").save(buf, format="PNG")
    return buf.getvalue()


def half(left: bool, shape=SHAPE) -> np.ndarray:
    mask = np.zeros(shape, dtype=bool)
    mask[:, : shape[1] // 2] = left
    mask[:, shape[1] // 2:] = not left
    return mask


def save_region(client, sample, mask, base_version=0):
    url = reverse("projects:api_sample_region", args=[sample.id]) + f"?base_version={base_version}"
    return client.put(url, png(mask), content_type="image/png")


def run(resource: str) -> int:
    return Worker(resource, poll_seconds=0).run(once=True)


def uploaded_sample(client, project, channels=("SNAP", "CCK")) -> Sample:
    for ch in channels:
        upload(client, project, f"A1_{ch}.tif", tiff(LEFT + RIGHT))
    run("cpu")
    return Sample.objects.get(project=project, prefix="A1")


# --------------------------------------------------------------------------- #
# The mask
# --------------------------------------------------------------------------- #
def test_masks_are_at_most_2048_px_on_their_long_side():
    assert regions.mask_size(600, 400) == (1, 600, 400)
    assert regions.mask_size(2448, 2460) == (2, 1224, 1230)
    assert regions.mask_size(5088, 4192) == (4, 1272, 1048)


def test_a_painted_mask_round_trips_and_bad_ones_are_refused():
    mask = half(left=True)
    assert (regions.decode(png(mask), (600, 400)) == mask).all()
    gray = io.BytesIO()
    PILImage.fromarray(mask.astype(np.uint8) * 255, "L").save(gray, format="PNG")
    assert (regions.decode(gray.getvalue(), (600, 400)) == mask).all()  # white = painted when opaque
    assert (regions.decode(regions.encode(mask), (600, 400)) == mask).all()
    with pytest.raises(ValueError, match="should be 300×200"):
        regions.decode(png(mask), (300, 200))
    with pytest.raises(ValueError):
        regions.decode(b"not a png", (600, 400))
    jpeg = io.BytesIO()
    PILImage.fromarray(mask.astype(np.uint8) * 255, "L").save(jpeg, format="JPEG")
    with pytest.raises(ValueError, match="PNG"):
        regions.decode(jpeg.getvalue(), (600, 400))


def test_inside_scales_between_channels_of_different_sizes(project):
    sample = Sample.objects.create(project=project, prefix="A1")
    region = Region(sample=sample, scale=1, width=600, height=400, mask=b"")
    mask = half(left=True)
    big = Image(width=1200, height=800)  # a channel imaged at twice the size
    assert regions.inside(region, mask, big, [(500, 100), (700, 100)]).tolist() == [True, False]


# --------------------------------------------------------------------------- #
# Waiting for a region
# --------------------------------------------------------------------------- #
def test_images_wait_for_their_region_and_saving_it_starts_them(login, user, project):
    client = login(user)
    sample = uploaded_sample(client, project)
    assert set(sample.images.values_list("status", flat=True)) == {ImageStatus.NEEDS_REGION}
    assert run("gpu") == 0
    status = client.get(reverse("projects:api_project_status", args=[project.id])).json()
    assert {i["status"] for i in status["images"]} == {"needs_region"} and status["regions"] == {}
    samples = client.get(reverse("projects:api_project_samples", args=[project.id])).json()["samples"]
    assert samples[0]["region"] is None

    response = save_region(client, sample, half(left=True))
    assert response.status_code == 200, response.content
    body = response.json()
    assert body["version"] == 1 and len(body["queued"]) == 2 and body["updated"] == {}
    assert set(sample.images.values_list("status", flat=True)) == {ImageStatus.QUEUED}
    status = client.get(reverse("projects:api_project_status", args=[project.id])).json()
    assert status["regions"] == {str(sample.id): 1}

    # Another channel added later doesn't wait: the sample has its region.
    upload(client, project, "A1_CHR.tif", tiff(LEFT))
    run("cpu")
    assert Image.objects.get(channel="CHR").status == ImageStatus.QUEUED

    # The saved mask comes back as painted, cached by version.
    got = client.get(reverse("projects:api_sample_region", args=[sample.id]))
    assert got["Content-Type"] == "image/png"
    assert (regions.decode(got.content, (600, 400)) == half(left=True)).all()
    assert client.get(reverse("projects:api_sample_region", args=[sample.id]),
                      HTTP_IF_NONE_MATCH=got["ETag"]).status_code == 304
    # Its edge, for drawing: the left half's border, in image pixels.
    edge = client.get(reverse("projects:api_sample_region", args=[sample.id]) + "?outline=1").json()
    assert edge["version"] == 1 and len(edge["polygons"]) == 1
    xs = [x for x, _ in edge["polygons"][0]]
    assert min(xs) == 0 and 299 <= max(xs) <= 300


def test_segmentation_hides_detections_outside_the_region(login, user, project):
    client = login(user)
    sample = uploaded_sample(client, project)
    save_region(client, sample, half(left=True))
    run("gpu")
    for image in sample.images.all():
        cells = list(image.cells.values_list("centroid_x", "status", "filter_reason"))
        assert len(cells) == 32
        assert all(status == "kept" for x, status, _ in cells if x < 300)
        assert all((status, reason) == ("filtered", regions.REASON) for x, status, reason in cells if x > 300)
        assert Job.objects.get(kind=JobKind.SEGMENT, image=image).result["n_outside_region"] == 16


def test_repainting_reapplies_without_segmenting_again_and_keeps_peoples_work(login, user, project):
    client = login(user)
    sample = uploaded_sample(client, project, channels=("SNAP",))
    save_region(client, sample, half(left=True))
    run("gpu")
    snap = sample.images.get()
    left_cell = snap.cells.filter(centroid_x__lt=300).first()
    hidden = snap.cells.filter(centroid_x__gt=300).order_by("cell_id")
    marked, kept_by_hand = hidden[0], hidden[1]
    Cell.objects.filter(pk=marked.pk).update(edited=True)  # someone decided on it: never touched
    Cell.objects.filter(pk=kept_by_hand.pk).update(status="kept", filter_reason="", edited=True)
    Cell.objects.filter(pk=left_cell.pk).update(status="filtered", filter_reason="round")  # a safeguard's call
    drawn = Cell.objects.create(image=snap, cell_id=999, polygons=[[[10, 10], [20, 10], [20, 20]]],
                                centroid_x=15, centroid_y=13, area=50, status="kept", source="human", edited=True)
    version = Image.objects.get(pk=snap.pk).cells_version
    n_jobs = Job.objects.count()

    response = save_region(client, sample, half(left=False), base_version=1)
    assert response.status_code == 200 and response.json()["updated"] == {str(snap.id): version + 1}
    assert Job.objects.count() == n_jobs  # no new segmentation
    cells = {c.pk: c for c in Cell.objects.filter(image=snap)}
    assert cells[marked.pk].status == "filtered" and cells[kept_by_hand.pk].status == "kept"
    assert cells[left_cell.pk].filter_reason == "round"  # stays filtered, for its own reason
    assert cells[drawn.pk].status == "kept"  # drawn by a person, left of the line or not
    model = [c for c in cells.values() if c.source == "model" and not c.edited and c.pk != left_cell.pk]
    assert all(c.status == "kept" for c in model if c.centroid_x > 300)
    assert all(c.filter_reason == regions.REASON for c in model if c.centroid_x < 300)


def test_grey_outlines_are_sent_only_inside_the_region_whatever_their_reason(login, user, project):
    client = login(user)
    sample = uploaded_sample(client, project, channels=("SNAP",))
    save_region(client, sample, half(left=True))
    run("gpu")
    snap = sample.images.get()
    left = list(snap.cells.filter(centroid_x__lt=300).order_by("cell_id"))
    right = list(snap.cells.filter(centroid_x__gt=300).order_by("cell_id"))
    # A safeguard runs before the region, so background detections carry its reason too.
    Cell.objects.filter(pk__in=[left[0].pk, right[0].pk]).update(status="filtered", filter_reason="dim")
    Cell.objects.filter(pk=left[1].pk).update(status="filtered", edited=True)   # a person said: not a cell
    Cell.objects.filter(pk=right[1].pk).update(status="filtered", edited=True)
    Cell.objects.filter(pk=right[2].pk).update(status="kept", edited=True)      # kept by a person, outside
    url = reverse("projects:api_image_cells", args=[snap.id])
    body = client.get(url + "?show=filtered").json()
    assert {c["id"] for c in body["cells"]} == {left[0].cell_id, left[1].cell_id}
    everything = client.get(url + "?show=all")
    body = everything.json()
    assert {c["id"] for c in body["cells"]} == {c.cell_id for c in left} | {right[2].cell_id}
    assert body["counts"] == {"kept": 15, "filtered": 2, "total": 17, "edited": 2, "filtered_edited": 1, "outside": 15}
    assert body["max_id"] == max(c.cell_id for c in left + right)  # new ids stay clear of the ones not sent

    # Redrawn over the right half: the grey ones shown follow it, even though no cell's reason says "outside".
    save_region(client, sample, half(left=False), base_version=1)
    again = client.get(url + "?show=all", HTTP_IF_NONE_MATCH=everything["ETag"])
    assert again.status_code == 200 and again.json()["region_version"] == 2
    grey = {c["id"] for c in again.json()["cells"] if c["status"] == "filtered"}
    assert grey == {right[0].cell_id, right[1].cell_id}


# --------------------------------------------------------------------------- #
# Saving: who, what and when
# --------------------------------------------------------------------------- #
def test_saving_checks_the_mask_the_version_and_the_snap_lease(login, make_user, user, project):
    client = login(user)
    sample = uploaded_sample(client, project, channels=("SNAP",))
    assert save_region(client, sample, half(left=True)[:200]).json()["error"] == "invalid_region"
    assert save_region(client, sample, np.zeros(SHAPE, dtype=bool)).json()["error"] == "empty_region"
    assert save_region(client, sample, half(left=True)).status_code == 200
    stale = save_region(client, sample, half(left=False), base_version=0)
    assert stale.status_code == 409 and stale.json()["version"] == 1

    other = make_user("other@example.com")
    Membership.objects.create(project=project, user=other, role=Role.EDITOR)
    ImageLock.objects.update_or_create(image=sample.images.get(), defaults={
        "holder": other, "expires_at": timezone.now() + timedelta(seconds=60)})
    locked = save_region(client, sample, half(left=False), base_version=1)
    assert locked.status_code == 423

    viewer = make_user("viewer@example.com")
    Membership.objects.create(project=project, user=viewer, role=Role.VIEWER)
    assert save_region(login(viewer), sample, half(left=False), base_version=1).status_code in (403, 404)


def test_the_region_is_painted_on_snap(login, user, project):
    client = login(user)
    sample = uploaded_sample(client, project, channels=("CCK",))
    response = save_region(client, sample, half(left=True))
    assert response.status_code == 409 and response.json()["error"] == "no_snap"
    assert Image.objects.get().status == ImageStatus.NEEDS_REGION


def test_a_snap_of_another_size_needs_a_new_region(login, user, project):
    client = login(user)
    sample = uploaded_sample(client, project, channels=("SNAP",))
    save_region(client, sample, half(left=True))
    assert regions.current(sample) is not None
    Image.objects.filter(sample=sample).update(width=1200, height=800)  # replaced by a bigger scan
    assert regions.current(sample) is None
    status = client.get(reverse("projects:api_project_status", args=[project.id])).json()
    assert status["regions"] == {}
    assert client.get(reverse("projects:api_sample_region", args=[sample.id])).status_code == 404
    # Painting the new one starts from version 0 again, as far as the screen knows.
    mask = np.ones((800, 1200), dtype=bool)
    assert save_region(client, sample, mask, base_version=0).json()["version"] == 2


def test_resegmenting_waits_for_a_region_too(user, project):
    from processing import queue

    sample = Sample.objects.create(project=project, prefix="A1")
    image = Image.objects.create(project=project, sample=sample, channel="SNAP", filename="A1_SNAP.tif",
                                 sha256="a" * 64, size_bytes=1, width=600, height=400, status=ImageStatus.DONE)
    assert queue.enqueue_segmentation(image, user) is None
    image.refresh_from_db()
    assert image.status == ImageStatus.NEEDS_REGION and not Job.objects.exists()
    paint_whole(sample)
    image.refresh_from_db()
    assert image.status == ImageStatus.QUEUED and Job.objects.get().image_id == image.id
