"""
resegment — segment images again, so the current filtering rules (settings.
CELLCOUNTS_CELL_RULES) apply to work done before them.

Only images nobody has reviewed: segmented by the app (not imported from
desktop review files), never edited in the web app, and with no edited, drawn
or rescanned cells. Anything a person has touched is left alone.

    python manage.py resegment --project "11132026" --dry-run
    python manage.py resegment --all-projects
"""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from processing import queue
from processing.models import Job, JobKind, JobStatus
from projects.models import Image, ImageStatus, Project


class Command(BaseCommand):
    help = "Segment unreviewed images again, so the current filtering rules apply to them."

    def add_arguments(self, parser):
        parser.add_argument("--project", action="append", default=[], help="Project name (repeatable).")
        parser.add_argument("--all-projects", action="store_true", help="Every project.")
        parser.add_argument("--dry-run", action="store_true", help="List the images; queue nothing.")

    def handle(self, *args, project, all_projects, dry_run, **options):
        if not project and not all_projects:
            raise CommandError("Name at least one --project, or pass --all-projects.")
        projects = Project.objects.all() if all_projects else Project.objects.filter(name__in=project)
        missing = set(project) - set(projects.values_list("name", flat=True))
        if missing:
            raise CommandError(f"No project named: {', '.join(sorted(missing))}")

        segmented = Job.objects.filter(kind=JobKind.SEGMENT, status=JobStatus.DONE).values("image_id")
        touched = Q(cells__edited=True) | ~Q(cells__source="model")
        images = (Image.objects.filter(project__in=projects, status=ImageStatus.DONE, web_edited_at__isnull=True,
                                       id__in=segmented)
                  .exclude(id__in=Image.objects.filter(touched).values("id"))
                  .select_related("project").order_by("project__name", "filename"))

        count = 0
        for image in images:
            count += 1
            self.stdout.write(f"{'would queue' if dry_run else 'queued'}  {image.project.name} / {image.filename}")
            if not dry_run:
                queue.enqueue_segmentation(image, image.project.owner)
        verb = "would be queued" if dry_run else "queued"
        self.stdout.write(f"{count} image{'' if count == 1 else 's'} {verb} for segmentation.")
