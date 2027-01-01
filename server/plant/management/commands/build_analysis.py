import json
import os
import shutil
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.template.loader import render_to_string
from django.utils import timezone

from plant import analysis, weather

PLOTLY = Path(__file__).resolve().parents[2] / "static/plant/plotly-basic.min.js"


def write(path, text):
    """Replace the file in one step, so a visitor never gets half a page."""
    new = path.with_name(path.name + ".new")
    new.write_text(text, encoding="utf-8")
    os.replace(new, path)


class Command(BaseCommand):
    help = "Work out how engine running affects gas use, and write the public page at /analysis/."

    def handle(self, **options):
        folder = Path(settings.ANALYSIS_ROOT)
        folder.mkdir(parents=True, exist_ok=True)
        saved = folder / "weather.json"
        try:
            temperatures = json.loads(saved.read_text())
        except (OSError, ValueError):
            temperatures = {}
        try:
            yesterday = timezone.localdate() - timedelta(days=1)
            temperatures |= weather.fetch(analysis.FIRST_DAY, yesterday.isoformat())
            write(saved, json.dumps(temperatures))
        except (OSError, ValueError) as e:
            self.stderr.write(f"Can't get the weather, so using what was saved: {e}")
        try:
            page = analysis.build(temperatures)
        except analysis.NotEnoughData as e:
            raise CommandError(f"The page was not changed. {e}")
        chart_data = {k: page[k] for k in (
            "days", "price", "typical", "examples", "steam_days_a_year", "model", "limits", "engines_at_once", "steam", "burner", "bull", "run", "scenarios",
        )}
        html = render_to_string("plant/analysis.html", {**page, "chart_data": chart_data, "built": timezone.localtime()})
        shutil.copyfile(PLOTLY, folder / PLOTLY.name)
        write(folder / "index.html", html)
        self.stdout.write(f"Wrote /analysis/ from {page['model']['days']} days")
