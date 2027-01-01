"""
:copyright: Copyright 2010, by Kevin Dunn
:license: BSD, see LICENSE file for details.
"""

import csv
import datetime
import io
import itertools
import json
import logging
import re
from functools import wraps

# Django imports
from django.core.cache import cache
from django.db.models import Count, OuterRef, Prefetch, Q, Subquery
from django.db.models.functions import Coalesce, TruncWeek
from django.http import FileResponse, HttpResponse, HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.template.response import TemplateResponse
from django.urls import reverse as django_reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache

# Model imports
from .models import DataFile, Dataset, Hit, Tag

log_file = logging.getLogger("datasetapp")

# Public download URLs, once lowercased, are restricted to a slug (letters,
# digits and hyphens; not the underscores that a SlugField also allows) and a
# 3-or-4-letter extension, matching Dataset.slug and DataFile.file_type (CSV /
# XLSX / XML / MAT). Anything else returns 404 — earlier the view raised ValueError
# on a missing/extra dot, which surfaced as a 500 and noise in the logs.
_DOWNLOAD_FILENAME_RE = re.compile(r"^[a-z0-9-]+\.[a-z]{3,4}$")

# Legacy ``/file/<slug>.xls`` links (the file_type was "XLS" before issue
# #113) still resolve to the now-"XLSX" DataFile row.
_DOWNLOAD_EXT_ALIASES = {"xls": "xlsx"}

# Cross-origin reads of ``/file/*`` (browser ``fetch()`` of a CSV from
# another site: notebooks, JupyterLite, Observable, teaching pages). The
# files are public and no cookie or credential is ever honoured on this
# path, so the wildcard origin is safe; ``Allow-Credentials`` is
# deliberately never sent, which is what keeps ``*`` harmless.
_CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    # Without this, JS can read the body but not the filename header.
    "Access-Control-Expose-Headers": "Content-Disposition, Content-Length",
    # Lets pages that opt into cross-origin isolation (COEP) load the file.
    "Cross-Origin-Resource-Policy": "cross-origin",
}
_CORS_PREFLIGHT_HEADERS = {
    "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
    "Access-Control-Max-Age": "86400",
}


def _set_headers(response, headers):
    for name, value in headers.items():
        response[name] = value


def allow_cross_origin(view):
    """
    Add CORS headers to every response from ``view``, 404s included.

    Headers go on error responses too, so a cross-origin caller sees the
    real 404 rather than an opaque "CORS error". An ``OPTIONS`` preflight
    (sent when the caller adds a non-simple header such as ``Range``) is
    answered here with a 204 and never reaches ``view``, so it cannot
    record a ``Hit``.
    """

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if request.method == "OPTIONS":
            response = HttpResponse(status=204)
            _set_headers(response, _CORS_PREFLIGHT_HEADERS)
            requested = request.headers.get("Access-Control-Request-Headers")
            if requested:
                response["Access-Control-Allow-Headers"] = requested
        else:
            response = view(request, *args, **kwargs)
        _set_headers(response, _CORS_HEADERS)
        return response

    return wrapper


# Homepage free-text search (issue #94). ``icontains`` keeps SQLite dev and
# Postgres prod in lock-step; the catalogue is small enough that a six-field
# OR-of-LIKEs is cheaper than the migration + dev/CI divergence Postgres FTS
# would impose.
_SEARCH_FIELDS = (
    "name",
    "description",
    "data_source",
    "author_name",
    "tags__name",
    "tags__description",
)
_SEARCH_MAX_LEN = 100
_SEARCH_MAX_TOKENS = 8


def _search_filter(query):
    """Build a ``Q`` that ANDs whitespace tokens, ORed across each text field.

    Only the first ``_SEARCH_MAX_TOKENS`` (8) whitespace-separated tokens
    are considered; anything beyond that is silently dropped so a runaway
    query string cannot balloon the OR-of-LIKEs into an unbounded number
    of joins.
    """
    q = Q()
    for token in query.split()[:_SEARCH_MAX_TOKENS]:
        per_token = Q()
        for field in _SEARCH_FIELDS:
            per_token |= Q(**{f"{field}__icontains": token})
        q &= per_token
    return q


@never_cache
def healthz(request):
    # Liveness probe for Docker HEALTHCHECK and any upstream
    # depends_on: condition: service_healthy. Must not touch the DB,
    # render a template, or be cacheable — Caddy/Cloudflare caching a
    # stale "ok" past a failure would defeat the check.
    return HttpResponse("ok\n", content_type="text/plain")


def _with_downloads_and_tags(queryset):
    """What the table of datasets shows beside the ``Dataset`` fields: its tags,
    and ``num_downloads``, the number of its ``Hit`` rows.

    Counted in a subquery, per dataset. Joining the hits instead gave the
    database every download to sort, once more for each tag when the caller had
    joined the tags: that made the homepage and the search slow.
    """
    hits = (
        Hit.objects.filter(dataset_hit__dataset=OuterRef("pk"))
        .values("dataset_hit__dataset")
        .annotate(n_hits=Count("*"))
        .values("n_hits")
    )
    tags = Prefetch("tags", queryset=Tag.objects.order_by("pk"))
    return queryset.annotate(
        num_downloads=Coalesce(Subquery(hits), 0)
    ).prefetch_related(tags)


def display_by_tag(request, tag):
    """
    Shows datasets whose tags start with the given prefix.

    Uses ``tags__name__startswith=tag`` rather than exact matching, so the
    filter ``tag='python'`` also surfaces datasets tagged 'python-data',
    'python-science', etc. The page header shows the description of the tag
    with exactly this name; without such a tag the page is a 404.
    """
    log_file.debug("Tag view for tag=%s" % tag)
    current_tag = get_object_or_404(Tag, name=tag)
    # ``.distinct()``: a dataset with two matching tags is listed once.
    dataset_list = _with_downloads_and_tags(
        Dataset.objects.filter(tags__name__startswith=tag).distinct()
    )

    context = {
        "dataset_list": dataset_list,
        "show_home_page": True,
        "current_tag": tag,
        "current_tag_description": current_tag.description,
    }

    return TemplateResponse(request, "datasetapp/all_datasets.html", context)


def display_all(request):
    """
    Displays all datasets in a table form, with brief summaries, except the
    hidden ones (``DatasetManager`` leaves those out everywhere). An optional
    ``?q=<terms>`` query string filters the list by substring across the
    dataset name, description, data source, author name, and tag name /
    description; whitespace splits the query into tokens that must all match.
    """
    raw = (request.GET.get("q") or "").strip()[:_SEARCH_MAX_LEN]
    qs = Dataset.objects.order_by("slug")
    if raw:
        # ``.distinct()`` collapses duplicate rows produced by the M2M tag
        # join.
        qs = qs.filter(_search_filter(raw)).distinct()
    dataset_list = _with_downloads_and_tags(qs)[:]
    context = {
        "dataset_list": dataset_list,
        "query": raw,
        "result_count": len(dataset_list) if raw else None,
    }
    return TemplateResponse(request, "datasetapp/all_datasets.html", context)


def _csv_preview(file_obj, max_rows=10, max_bytes=100 * 1024):
    """Returns the first ``max_rows + 1`` rows of a CSV ``DataFile``, or None when there is nothing
    to preview. The template shows the first row as the header.

    An empty file gives ``[]``. Returns ``None`` in exactly three cases:
    ``file_obj`` is ``None``, its ``file_type`` is not ``CSV``, or
    opening/reading the file or CSV parsing raises (logged as a warning).
    Decoding cannot raise because ``bytes.decode("utf-8", errors="replace")``
    substitutes U+FFFD for any invalid byte instead of raising
    ``UnicodeDecodeError``. A file larger than ``max_bytes`` is **not**
    rejected — the read is a single ``fh.read(max_bytes)``, so an oversize file
    is silently truncated at that boundary and the preview is built from the
    leading slice, which may end mid-row.

    The CSV is parsed with the default ``csv.excel`` dialect — the previous
    ``csv.Sniffer().sniff(...)`` call was reachable from any visitor hitting
    the detail page and has known catastrophic-backtracking behaviour on
    adversarial CSV input, so a malicious upload could pin a worker.
    Deterministic dialect = no DoS; the trade-off is that semicolon /
    tab-separated files now render as a single-column preview, which is
    acceptable for a preview (the underlying download is unaffected).
    """
    if file_obj is None or file_obj.file_type.upper() != "CSV":
        return None
    cache_key = f"csv_preview:{file_obj.id}:{max_rows}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    try:
        with file_obj.link_to_file.open("rb") as fh:
            raw = fh.read(max_bytes)
        text = raw.decode("utf-8", errors="replace")
        reader = csv.reader(io.StringIO(text), csv.excel)
        rows = list(itertools.islice(reader, max_rows + 1))
    except Exception as e:
        log_file.warning("CSV preview failed for DataFile %s: %s", file_obj.id, e)
        rows = None
    cache.set(cache_key, rows, 60 * 60)
    return rows


_SPARKLINE_WEEKS = 7 * 52  # roughly seven years; issue #104


def _download_series(dataset, weeks=_SPARKLINE_WEEKS):
    """List of ``[yyyy-mm-dd, total_for_week]`` pairs for the last ``weeks`` weeks.

    Each bucket is the total download count for the week that starts on that
    Monday; the series is zero-filled for weeks with no downloads. Weekly
    aggregation makes a multi-year window legible — a daily series over seven
    years is a single noisy band at the resolution of a sparkline.
    """
    cache_key = f"download_series:{dataset.pk}:weekly_total:{weeks}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    today = timezone.now().date()
    end_week = today - datetime.timedelta(days=today.weekday())
    start_week = end_week - datetime.timedelta(weeks=weeks - 1)
    counts = (
        Hit.objects.filter(
            dataset_hit__dataset=dataset, date_and_time__date__gte=start_week
        )
        .annotate(week=TruncWeek("date_and_time"))
        .values("week")
        .annotate(n=Count("id"))
    )
    counts_by_week = {}
    for row in counts:
        wk = row["week"]
        # TruncWeek returns a datetime; reduce to a date for keying.
        if hasattr(wk, "date"):
            wk = wk.date()
        counts_by_week[wk] = row["n"]
    series = [
        [
            (start_week + datetime.timedelta(weeks=i)).isoformat(),
            counts_by_week.get(start_week + datetime.timedelta(weeks=i), 0),
        ]
        for i in range(weeks)
    ]
    cache.set(cache_key, series, 60 * 60)
    return series


def about_dataset(request, dataset_name=None):
    """
    Render the detail page for one dataset.

    ``dataset_name`` is the URL slug; it is lowercased and looked up
    against ``Dataset.slug``. An unknown slug, or that of a hidden dataset,
    logs an error and redirects to the homepage rather than 404 (legacy
    behaviour kept for any stale inbound link). For a valid slug, the view
    collects the dataset's ``DataFile`` rows, computes prev/next slugs from
    the homepage's slug-sorted ordering, builds an in-page CSV preview and
    the Python-quickstart download URL (both ``None`` without a CSV file),
    counts ``Hit`` rows for the first ``DataFile`` (``num_hits``) and reads
    the earliest recorded download timestamp across every ``DataFile`` of
    this dataset (``first_hit_at``), builds a canonical absolute URL to
    this page for the Share button (``share_url``), and serializes the
    seven-year weekly download series for the sparkline.

    Returns a ``TemplateResponse`` rendering
    ``datasetapp/dataset_info.html``. The view itself does not write a
    ``Hit`` row - hit-logging happens in ``download_dataset`` when the
    visitor actually fetches a file.
    """
    # django-name='dataset-about-a-dataset'

    # "slug" is the unique key in the "Dataset" table
    ds = Dataset.objects.filter(slug=dataset_name.lower()).first()
    if ds is None:
        log_file.error("An invalid dataset was requested: %s", dataset_name.lower())
        return HttpResponseRedirect(django_reverse("datasetapp:dataset-home-page"))

    files = DataFile.objects.filter(dataset=ds)

    # Prev/next navigation: use the same slug ordering as the homepage table.
    ordered_slugs = list(
        Dataset.objects.order_by("slug").values_list("slug", flat=True)
    )
    idx = ordered_slugs.index(ds.slug)
    prev_slug = ordered_slugs[idx - 1] if idx > 0 else None
    next_slug = ordered_slugs[idx + 1] if idx < len(ordered_slugs) - 1 else None
    prev_dataset = Dataset.objects.get(slug=prev_slug) if prev_slug else None
    next_dataset = Dataset.objects.get(slug=next_slug) if next_slug else None

    # CSV preview (skip when dataset is hidden, defence in depth).
    csv_file = files.filter(file_type__iexact="CSV").first()
    preview_rows = _csv_preview(csv_file) if not ds.is_hidden else None

    # ``download_dataset`` parses its URL as ``{slug}.{ext}``.
    dfile = files[0]
    download_file_name = f"{ds.slug}.{dfile.file_type.lower()}"

    # Python quickstart (only when a CSV is available).
    quickstart_url = None
    if csv_file is not None and not ds.is_hidden:
        quickstart_url = request.build_absolute_uri(
            django_reverse(
                "datasetapp:dataset-download",
                kwargs={"file_name": f"{ds.slug}.csv"},
            )
        )

    share_url = request.build_absolute_uri(
        django_reverse(
            "datasetapp:dataset-about-a-dataset",
            kwargs={"dataset_name": ds.slug},
        )
    )

    context = {
        "ds": ds,
        "dfile": dfile,
        "download_file_name": download_file_name,
        "num_hits": Hit.objects.filter(dataset_hit=dfile).count(),
        "first_hit_at": (
            Hit.objects.filter(dataset_hit__dataset=ds)
            .order_by("date_and_time")
            .values_list("date_and_time", flat=True)
            .first()
        ),
        "prev_dataset": prev_dataset,
        "next_dataset": next_dataset,
        "preview_rows": preview_rows,
        "quickstart_url": quickstart_url,
        "share_url": share_url,
        "download_series_json": json.dumps(_download_series(ds)),
    }
    return TemplateResponse(request, "datasetapp/dataset_info.html", context)


@allow_cross_origin
def download_dataset(request, file_name=None):
    """
    Serve one dataset file and record the download.

    ``file_name`` is the trailing component of the public URL
    (``/file/<name>.<ext>``); it is lowercased, so that upper-case
    letters work too, and then matched against ``_DOWNLOAD_FILENAME_RE``
    (``^[a-z0-9-]+\\.[a-z]{3,4}$``) before any DB lookup, so a stray dot,
    an underscore or a missing extension returns 404 instead of crashing
    with a ``ValueError``. The base name resolves to ``Dataset.slug``; the extension (folded through
    ``_DOWNLOAD_EXT_ALIASES`` so the legacy ``.xls`` still hits the now-
    ``XLSX`` row) selects the matching ``DataFile``. If either lookup
    fails the view returns a 404.

    On success the view writes one ``Hit`` row pointing at the ``DataFile``
    (the download counter and sparkline are built from that table), before
    the visitor has received the file, and returns a ``FileResponse``
    streaming the bytes from ``MEDIA_ROOT`` with ``Content-Disposition:
    attachment; filename=<file_name>``. Hit-table write failures are
    logged but never break the download (the bytes are what the visitor
    came for).

    We arrive by: http://localhost/file/cheddar-cheese.csv
    Django streams the file body directly via ``FileResponse``. The earlier
    implementation returned a 302 to ``/media/datasets/cheddar-cheese.csv``,
    which doubled the surface exposed to Cloudflare's Bot Fight Mode and
    caused 403s for ``urllib`` / ``pandas.read_csv`` clients (issue #86).

    ``@allow_cross_origin`` adds CORS headers so a browser on another
    origin can ``fetch()`` the file directly.
    """
    # django-name='dataset-download'
    file_name = (file_name or "").lower()

    # Reject anything that isn't slug+single-dot+3-or-4-letter extension up
    # front, so a stray dot (or no dot at all) returns 404 rather than
    # crashing the view with a ValueError that surfaces as a 500. The
    # 4-letter case is the ``XLSX`` file type added in issue #113.
    if not _DOWNLOAD_FILENAME_RE.match(file_name):
        log_file.warning("Rejected malformed download filename: %r", file_name)
        return HttpResponse("File not found", status=404)

    base_name, extension = file_name.rsplit(".", 1)
    extension = _DOWNLOAD_EXT_ALIASES.get(extension, extension)

    # Which ``dataset`` object did this come from.  The file_name is the same
    # as the ``dataset`` object's slug (also the primary key) field.
    # Once we have the dataset, we can narrow down the file type with the
    # extension.
    dataset_instance = Dataset.objects.filter(slug=base_name).first()
    if dataset_instance is None:
        log_file.warning(
            "File not found; user request = %s; base_name=%s" % (file_name, base_name)
        )
        return HttpResponse("File not found", status=404)

    try:
        file_obj = DataFile.objects.filter(
            dataset=dataset_instance, file_type=extension.upper()
        )[0]
    except IndexError:
        log_file.error(
            "Data set instance exists, but file type (%s) was not "
            "found: %s" % (extension.upper(), str(dataset_instance))
        )
        return HttpResponse("Not found", status=404)

    # Increment hit counter
    try:
        Hit(dataset_hit=file_obj).save()
    except Exception as e:
        log_file.error("Failed to create Hit object: {0}".format(e))

    log_file.info("Successfully downloaded file: %s" % file_name)

    # FileResponse takes ownership of the file handle and closes it when the
    # response finishes streaming, so no `with` block is needed.
    return FileResponse(
        file_obj.link_to_file.open("rb"),
        as_attachment=True,
        filename=file_name,
    )
