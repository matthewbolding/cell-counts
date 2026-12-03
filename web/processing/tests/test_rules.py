"""Filtering after Cellpose: the per-channel rules, simpler outlines, kept-only
loading of cells, and re-segmenting unreviewed work."""

from __future__ import annotations

import io
import json

import numpy as np
import pytest
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone
from skimage.draw import disk, ellipse

from processing import segmentation
from processing.models import Job, JobKind, JobStatus
from projects.models import Cell, ImageStatus, Project, Sample
from projects.tests.test_projects import add_cell, make_image
from uploads.tests.helpers import paint_whole

pytestmark = pytest.mark.django_db

RULES = {"min_brightness": 500, "min_area": 800, "max_roundness": 0.9}


def label_image():
    """Four detections: a real cell (big, bright, oval), a dim one, a small
    bright one, and a big bright perfect circle."""
    masks = np.zeros((200, 400), dtype=np.int32)
    gray = np.zeros((200, 400), dtype=np.float32)
    rr, cc = ellipse(50, 60, 20, 38)
    masks[rr, cc], gray[rr, cc] = 1, 1500
    rr, cc = ellipse(50, 180, 20, 38)
    masks[rr, cc], gray[rr, cc] = 2, 40
    rr, cc = disk((150, 60), 10)
    masks[rr, cc], gray[rr, cc] = 3, 2000
    rr, cc = disk((150, 200), 25)
    masks[rr, cc], gray[rr, cc] = 4, 2000
    return masks, gray


class Fixed:
    def __init__(self, masks):
        self.masks = masks

    def eval(self, *args, **kwargs):
        return self.masks, None, None


def test_rules_give_a_reason_for_every_dropped_detection():
    masks, gray = label_image()
    assert segmentation.filter_rules(masks, gray, RULES) == {2: "dim", 3: "small", 4: "round"}
    # CCK's rule now: only too round (the small speck is round too).
    assert segmentation.filter_rules(masks, gray, {"max_roundness": 0.9}) == {3: "round", 4: "round"}


def test_run_keeps_every_detection_and_records_the_rules():
    masks, gray = label_image()
    result = segmentation.run(Fixed(masks), gray, rules=RULES)
    cells = {c["id"]: (c["status"], c["filter_reason"]) for c in result["cells"]}
    assert cells == {1: ("kept", None), 2: ("filtered", "dim"), 3: ("filtered", "small"), 4: ("filtered", "round")}
    assert result["params"]["rules"] == RULES and result["params"]["rules_version"] == segmentation.RULES_VERSION
    # No rules for the channel (CHR): nothing filtered, but still the current
    # pipeline's work, so the region of interest applies to it.
    chr_ = segmentation.run(Fixed(masks), gray, rules={})
    assert all(c["status"] == "kept" for c in chr_["cells"]) and chr_["params"]["rules_version"]
    # Filtering off: not marked, so nothing later touches it.
    plain = segmentation.run(Fixed(masks), gray)
    assert all(c["status"] == "kept" for c in plain["cells"]) and "rules_version" not in plain["params"]


def test_outlines_are_simplified_within_half_a_pixel():
    masks = np.zeros((120, 120), dtype=np.int32)
    rr, cc = ellipse(60, 60, 40, 25, rotation=0.6)
    masks[rr, cc] = 1
    from skimage.measure import find_contours, regionprops

    prop = regionprops(masks)[0]
    full = find_contours(np.pad(prop.image, 1).astype(np.uint8), 0.5)[0]
    ring = np.array(segmentation._polygons_for_region(prop)[0])[:, ::-1]  # back to (row, col)
    ring -= np.array([prop.bbox[0] - 1, prop.bbox[1] - 1])
    assert len(ring) * 3 < len(full)
    # Every original boundary point is within half a pixel of the simplified outline.
    seg_a, seg_b = ring[:-1], ring[1:]
    d = seg_b - seg_a
    t = np.clip(((full[:, None, :] - seg_a) * d).sum(-1) / np.maximum((d * d).sum(-1), 1e-12), 0, 1)
    nearest = np.min(np.linalg.norm(full[:, None, :] - (seg_a + t[..., None] * d), axis=-1), axis=1)
    assert nearest.max() <= 0.5 + 1e-6


# --------------------------------------------------------------------------- #
# Loading cells
# --------------------------------------------------------------------------- #
@pytest.fixture
def project(user):
    return Project.objects.create(owner=user, name="Cohort A")


@pytest.fixture
def sample(project):
    return Sample.objects.create(project=project, prefix="A1")


def test_cells_load_kept_only_with_counts_for_everything(login, user, project, sample):
    image = make_image(project, sample, "CCK", cells_version=3)
    add_cell(image, 1, 20, 20)
    add_cell(image, 7, 40, 20, status="filtered")
    add_cell(image, 3, 60, 20, status="filtered")
    Cell.objects.filter(image=image, cell_id=3).update(edited=True)
    client = login(user)
    url = reverse("projects:api_image_cells", args=[image.id])

    kept = client.get(url)
    body = kept.json()
    assert [c["id"] for c in body["cells"]] == [1]
    assert body["counts"] == {"kept": 1, "filtered": 2, "total": 3, "edited": 1, "filtered_edited": 1, "outside": 0}
    assert body["max_id"] == 7  # new cells must not reuse a hidden filtered cell's number
    assert [c["id"] for c in client.get(url + "?show=filtered").json()["cells"]] == [3, 7]
    assert len(client.get(url + "?show=all").json()["cells"]) == 3
    assert client.get(url + "?show=everything").status_code == 400

    # Unchanged since last time: 304, no body.
    again = client.get(url, HTTP_IF_NONE_MATCH=kept["ETag"])
    assert again.status_code == 304 and not again.content
    image.cells_version += 1
    image.save()
    assert client.get(url, HTTP_IF_NONE_MATCH=kept["ETag"]).status_code == 200


def test_view_choices_are_remembered(login, user, project):
    client = login(user)
    url = reverse("projects:api_ui_state", args=[project.id])
    saved = {"hide_filtered": True, "show_region": False, "region_tool": "lasso", "region_brush": 0.05}
    state = client.put(url, json.dumps(saved), content_type="application/json").json()["ui_state"]
    assert saved.items() <= state.items()
    bad = {"hide_filtered": "yes", "region_tool": "crayon", "region_brush": 9}
    state = client.put(url, json.dumps(bad), content_type="application/json").json()["ui_state"]
    assert saved.items() <= state.items()  # invalid values are ignored


# --------------------------------------------------------------------------- #
# Re-segmenting work nobody has reviewed
# --------------------------------------------------------------------------- #
def test_resegment_only_queues_unreviewed_model_output(user, project, sample):
    def segmented(channel, **extra):
        image = make_image(project, sample, channel, **extra)
        Job.objects.create(kind=JobKind.SEGMENT, user=user, project=project, image=image, status=JobStatus.DONE,
                           resource="gpu")
        return image

    fresh = segmented("SNAP")
    add_cell(fresh, 1, 20, 20)
    paint_whole(sample)
    reviewed = segmented("CCK", web_edited_at=timezone.now())
    drawn = segmented("CHR")
    Cell.objects.create(image=drawn, cell_id=1, polygons=[[[0, 0], [9, 0], [9, 9]]], centroid_x=4, centroid_y=3,
                        area=40, status="kept", source="human", edited=True)
    imported = make_image(project, Sample.objects.create(project=project, prefix="B1"), "SNAP")  # no segment job

    out = io.StringIO()
    call_command("resegment", "--project", project.name, "--dry-run", stdout=out)
    assert "A1_SNAP.tif" in out.getvalue() and "1 image would be queued" in out.getvalue()
    assert not Job.objects.filter(status=JobStatus.QUEUED).exists()

    call_command("resegment", "--project", project.name, stdout=io.StringIO())
    queued = Job.objects.filter(kind=JobKind.SEGMENT, status=JobStatus.QUEUED)
    assert list(queued.values_list("image_id", flat=True)) == [fresh.id]
    for image in (reviewed, drawn, imported):
        image.refresh_from_db()
        assert image.status == ImageStatus.DONE
