"""
Smoke tests for the four views in datasetapp.

These tests use SQLite (matching DJANGO_DEBUG=1 in dev), and exercise URL
resolution + the happy path of each view, plus the unknown-slug redirect.
They deliberately do NOT assert page content beyond status codes — the goal
is a CI tripwire for accidental view-level breakage, not template coverage.
"""

import datetime
import json
from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone

from datasetapp.models import DataFile, Dataset, Hit, Tag


@pytest.fixture
def dataset(db):
    return Dataset.objects.create(
        name="Iris",
        slug="iris",
        description="Iris flowers dataset.",
        author_name="R. A. Fisher",
        usage_restrictions="None",
        data_source="Original publication, 1936.",
    )


CSV_FIXTURE_BYTES = b"sepal,petal\n5.1,1.4\n4.9,1.4\n"


@pytest.fixture
def csv_file(db, dataset, settings, tmp_path):
    # download_dataset now streams the file via FileResponse, so the bytes
    # must actually exist on disk under MEDIA_ROOT.
    settings.MEDIA_ROOT = tmp_path
    datasets_dir = tmp_path / "datasets"
    datasets_dir.mkdir()
    (datasets_dir / "iris.csv").write_bytes(CSV_FIXTURE_BYTES)
    return DataFile.objects.create(
        file_type="CSV",
        link_to_file="datasets/iris.csv",
        dataset=dataset,
    )


@pytest.fixture
def tag(db, dataset):
    t = Tag.objects.create(name="chemistry", description="Chemistry datasets")
    dataset.tags.add(t)
    return t


def test_home_returns_200(client, dataset):
    response = client.get(reverse("datasetapp:dataset-home-page"))
    assert response.status_code == 200


def test_home_renders_downloads_column_with_per_dataset_counts(
    client, dataset, csv_file
):
    Hit.objects.create(dataset_hit=csv_file)
    Hit.objects.create(dataset_hit=csv_file)
    response = client.get(reverse("datasetapp:dataset-home-page"))
    body = response.content.decode()
    assert response.status_code == 200
    assert 'data-sort-key="downloads"' in body
    assert 'class="dataset-downloads"' in body
    assert 'data-sort-value="2"' in body


def test_tag_view_does_not_double_count_downloads(client, db):
    ds = Dataset.objects.create(
        name="Multi",
        slug="multi",
        description="d",
        author_name="a",
        usage_restrictions="None",
        data_source="s",
    )
    df = DataFile.objects.create(
        file_type="CSV", link_to_file="datasets/multi.csv", dataset=ds
    )
    # Two tags both starting with "chem" would otherwise multiply the Hit
    # count via the M2M join in display_by_tag.
    for tag_name in ("chem", "chemistry"):
        t = Tag.objects.create(name=tag_name, description="x")
        ds.tags.add(t)
    Hit.objects.create(dataset_hit=df)
    Hit.objects.create(dataset_hit=df)
    Hit.objects.create(dataset_hit=df)

    response = client.get(reverse("datasetapp:dataset-by-tag", args=["chem"]))
    body = response.content.decode()
    assert response.status_code == 200
    assert 'data-sort-value="3"' in body
    assert 'data-sort-value="6"' not in body


def _make_dataset(slug, name, description="d", data_source="s", author_name="a"):
    return Dataset.objects.create(
        name=name,
        slug=slug,
        description=description,
        author_name=author_name,
        usage_restrictions="None",
        data_source=data_source,
    )


def test_home_search_matches_substring_in_name(client, db):
    _make_dataset("iris", "Iris")
    _make_dataset("cheese", "Cheddar Cheese")
    response = client.get(reverse("datasetapp:dataset-home-page"), {"q": "iri"})
    body = response.content.decode()
    assert response.status_code == 200
    assert ">Iris</a>" in body
    assert ">Cheddar Cheese</a>" not in body
    assert "1 result for" in body


def test_home_search_matches_substring_in_description(client, db):
    _make_dataset("alpha", "Alpha", description="Contains XYZUNIQUE marker.")
    _make_dataset("beta", "Beta", description="Different content.")
    response = client.get(reverse("datasetapp:dataset-home-page"), {"q": "xyzunique"})
    body = response.content.decode()
    assert response.status_code == 200
    assert ">Alpha</a>" in body
    assert ">Beta</a>" not in body


def test_home_search_matches_via_tag_name(client, db):
    tagged = _make_dataset("tagged", "Tagged")
    untagged = _make_dataset("untagged", "Untagged")  # noqa: F841
    t = Tag.objects.create(name="chemistry", description="Chemistry datasets")
    tagged.tags.add(t)
    response = client.get(reverse("datasetapp:dataset-home-page"), {"q": "chem"})
    body = response.content.decode()
    assert response.status_code == 200
    assert ">Tagged</a>" in body
    assert ">Untagged</a>" not in body


def test_home_search_no_results_renders_empty_state(client, db):
    _make_dataset("iris", "Iris")
    response = client.get(
        reverse("datasetapp:dataset-home-page"), {"q": "zzznotfoundzzz"}
    )
    body = response.content.decode()
    assert response.status_code == 200
    assert "No datasets matched" in body
    assert "0 results for" in body


def test_home_search_does_not_double_count_via_tag_join(client, db):
    ds = _make_dataset("multi", "Multi")
    for tag_name in ("chem", "chemistry"):
        t = Tag.objects.create(name=tag_name, description="x")
        ds.tags.add(t)
    response = client.get(reverse("datasetapp:dataset-home-page"), {"q": "chem"})
    body = response.content.decode()
    assert response.status_code == 200
    # Without `.distinct()` the M2M tag join would produce two rows.
    assert body.count('class="dataset-row"') == 1


def test_home_without_search_renders_intro_message(client, dataset):
    response = client.get(reverse("datasetapp:dataset-home-page"))
    body = response.content.decode()
    assert response.status_code == 200
    assert 'id="special_message"' in body
    assert "result for" not in body


# The list pages render descriptions through |summarise (v1.16.0). The
# previous |striptags fused block-level markup into run-on words and printed
# "None" for a dataset with no dimensions recorded.


@pytest.fixture
def marked_up_dataset(db):
    return Dataset.objects.create(
        name="Batch polymerization",
        slug="batch-polymerization",
        description=(
            "<p>Variables 1, 2, 3: reactor temperatures</p>"
            "<ul><li>variables 6 and 7 are heating media</li></ul>"
        ),
        author_name="A. N. Other",
        usage_restrictions="None",
        data_source="A paper.",
    )


@pytest.mark.parametrize(
    "url_name,args",
    [("datasetapp:dataset-home-page", []), ("datasetapp:dataset-by-tag", ["batch"])],
)
def test_list_pages_do_not_fuse_block_markup(client, marked_up_dataset, url_name, args):
    if args:
        marked_up_dataset.tags.add(
            Tag.objects.create(name="batch", description="Batch process data")
        )
    body = client.get(reverse(url_name, args=args)).content.decode()
    assert "temperaturesvariables" not in body
    assert "reactor temperatures; variables 6" in body


def test_list_page_omits_none_for_missing_rows_and_cols(client, marked_up_dataset):
    assert marked_up_dataset.rows is None
    body = client.get(reverse("datasetapp:dataset-home-page")).content.decode()
    assert (
        '<td class="dataset-rows" data-sort-key="rows" data-sort-value=""></td>' in body
    )
    assert (
        '<td class="dataset-cols" data-sort-key="cols" data-sort-value=""></td>' in body
    )


def test_about_known_slug_returns_200(client, dataset, csv_file):
    response = client.get(
        reverse("datasetapp:dataset-about-a-dataset", args=[dataset.slug])
    )
    assert response.status_code == 200


def test_about_unknown_slug_redirects_home(client, db):
    response = client.get(
        reverse("datasetapp:dataset-about-a-dataset", args=["does-not-exist"])
    )
    assert response.status_code == 302
    assert response.url == reverse("datasetapp:dataset-home-page")


def test_tag_view_lists_a_dataset_with_two_matching_tags_once(client, dataset):
    dataset.tags.add(*(Tag.objects.create(name=n) for n in ("python", "python-data")))

    response = client.get("/tag/python")

    assert list(response.context["dataset_list"]) == [dataset]


@pytest.mark.parametrize("address", ["/tag/nothing-here", "/tag/pyth"])
def test_tag_view_unknown_tag_returns_404(client, db, address):
    Tag.objects.create(name="python")

    assert client.get(address).status_code == 404


def test_home_page_queries_do_not_grow_with_the_datasets(
    client, db, django_assert_num_queries
):
    for i in range(5):
        row = Dataset.objects.create(name=f"Data {i}", slug=f"data-{i}")
        row.tags.add(Tag.objects.create(name=f"tag-{i}"))

    with django_assert_num_queries(2):  # the datasets, and all their tags
        client.get("/")


def test_tag_view_returns_200(client, dataset, tag):
    response = client.get(reverse("datasetapp:dataset-by-tag", args=[tag.name]))
    assert response.status_code == 200


def test_download_known_file_streams_bytes_and_increments_hits(
    client, dataset, csv_file
):
    before = Hit.objects.count()
    response = client.get(reverse("datasetapp:dataset-download", args=["iris.csv"]))
    assert response.status_code == 200
    assert Hit.objects.count() == before + 1
    assert response["Content-Disposition"] == 'attachment; filename="iris.csv"'
    assert b"".join(response.streaming_content) == CSV_FIXTURE_BYTES


def test_download_malformed_filename_returns_404_without_hit(client, dataset, csv_file):
    before = Hit.objects.count()
    response = client.get(reverse("datasetapp:dataset-download", args=["NOT-A-SLUG"]))
    assert response.status_code == 404
    assert Hit.objects.count() == before


XLSX_FIXTURE_BYTES = b"PK\x03\x04 fake xlsx body"


@pytest.fixture
def xlsx_file(db, dataset, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    datasets_dir = tmp_path / "datasets"
    datasets_dir.mkdir()
    (datasets_dir / "iris.xlsx").write_bytes(XLSX_FIXTURE_BYTES)
    return DataFile.objects.create(
        file_type="XLSX",
        link_to_file="datasets/iris.xlsx",
        dataset=dataset,
    )


def test_download_xlsx_file_streams_bytes(client, dataset, xlsx_file):
    response = client.get(reverse("datasetapp:dataset-download", args=["iris.xlsx"]))
    assert response.status_code == 200
    assert b"".join(response.streaming_content) == XLSX_FIXTURE_BYTES


def test_download_legacy_xls_url_resolves_to_xlsx_row(client, dataset, xlsx_file):
    # Pre-#113 links used the .xls extension; they must still resolve.
    response = client.get(reverse("datasetapp:dataset-download", args=["iris.xls"]))
    assert response.status_code == 200
    assert b"".join(response.streaming_content) == XLSX_FIXTURE_BYTES


def test_about_includes_prev_next_when_neighbours_exist(client, db):
    for slug, name in [("a-set", "Alpha"), ("b-set", "Beta"), ("c-set", "Gamma")]:
        ds = Dataset.objects.create(
            name=name,
            slug=slug,
            description="d",
            author_name="a",
            usage_restrictions="None",
            data_source="s",
        )
        DataFile.objects.create(
            file_type="CSV", link_to_file=f"datasets/{slug}.csv", dataset=ds
        )

    response = client.get(reverse("datasetapp:dataset-about-a-dataset", args=["b-set"]))
    body = response.content.decode()
    assert response.status_code == 200
    assert "/info/a-set" in body
    assert "/info/c-set" in body

    # Boundary datasets only have one neighbour link.
    first = client.get(
        reverse("datasetapp:dataset-about-a-dataset", args=["a-set"])
    ).content.decode()
    assert "/info/b-set" in first
    assert "/info/c-set" not in first
    last = client.get(
        reverse("datasetapp:dataset-about-a-dataset", args=["c-set"])
    ).content.decode()
    assert "/info/b-set" in last
    assert "/info/a-set" not in last


def test_about_csv_preview_renders_when_csv_present(client, dataset, csv_file):
    fake_rows = [["sepal", "petal"], ["5.1", "1.4"], ["4.9", "1.4"]]
    with patch("datasetapp.views._csv_preview", return_value=fake_rows):
        response = client.get(
            reverse("datasetapp:dataset-about-a-dataset", args=[dataset.slug])
        )
    body = response.content.decode()
    assert response.status_code == 200
    assert "Preview (first 2 rows)" in body
    assert "sepal" in body and "petal" in body
    assert "5.1" in body and "4.9" in body


def test_about_omits_preview_when_only_non_csv_files(client, db):
    ds = Dataset.objects.create(
        name="X",
        slug="x",
        description="d",
        author_name="a",
        usage_restrictions="None",
        data_source="s",
    )
    DataFile.objects.create(file_type="MAT", link_to_file="datasets/x.mat", dataset=ds)
    response = client.get(reverse("datasetapp:dataset-about-a-dataset", args=["x"]))
    assert response.status_code == 200
    assert "dataset-preview" not in response.content.decode()


def test_about_renders_share_button_with_absolute_url(client, dataset, csv_file):
    response = client.get(
        reverse("datasetapp:dataset-about-a-dataset", args=[dataset.slug])
    )
    body = response.content.decode()
    assert response.status_code == 200
    expected = response.wsgi_request.build_absolute_uri(
        reverse("datasetapp:dataset-about-a-dataset", args=[dataset.slug])
    )
    assert 'class="share-btn"' in body
    assert f'data-share-url="{expected}"' in body
    assert f'data-share-title="{dataset.name}"' in body


def test_healthz_returns_200_plain_ok(client, db):
    response = client.get(reverse("datasetapp:healthz"))
    assert response.status_code == 200
    assert response.content == b"ok\n"
    assert response.headers["Content-Type"].startswith("text/plain")


def test_healthz_disables_caching(client, db):
    # @never_cache must be applied so Caddy/Cloudflare can't serve a stale
    # "ok" past the point of failure.
    response = client.get(reverse("datasetapp:healthz"))
    cache_control = response.headers.get("Cache-Control", "")
    assert "no-cache" in cache_control
    assert "no-store" in cache_control
    assert "max-age=0" in cache_control


def test_healthz_does_not_record_a_hit(client, db):
    before = Hit.objects.count()
    client.get(reverse("datasetapp:healthz"))
    assert Hit.objects.count() == before


def test_about_renders_download_meta_with_first_hit_month(client, dataset, csv_file):
    # Two hits on different days; the earliest one drives the "since <Mon YYYY>"
    # tail on the download counter. ``Hit.date_and_time`` has ``auto_now=True``,
    # so we have to ``.update()`` the timestamp post-create to keep it from
    # being clobbered.
    earliest = timezone.make_aware(datetime.datetime(2020, 2, 14, 12, 0))
    later = timezone.make_aware(datetime.datetime(2024, 7, 1, 9, 0))
    h1 = Hit.objects.create(dataset_hit=csv_file)
    h2 = Hit.objects.create(dataset_hit=csv_file)
    Hit.objects.filter(pk=h1.pk).update(date_and_time=earliest)
    Hit.objects.filter(pk=h2.pk).update(date_and_time=later)
    response = client.get(
        reverse("datasetapp:dataset-about-a-dataset", args=[dataset.slug])
    )
    body = response.content.decode()
    assert response.status_code == 200
    assert "2 downloads since Feb 2020" in body


def test_about_omits_since_clause_when_no_hits(client, dataset, csv_file):
    response = client.get(
        reverse("datasetapp:dataset-about-a-dataset", args=[dataset.slug])
    )
    body = response.content.decode()
    assert response.status_code == 200
    assert "0 downloads" in body
    assert "since" not in body.split('class="download-meta"')[1].split("</p>")[0]


def test_about_includes_download_series_for_sparkline(client, dataset, csv_file):
    Hit.objects.create(dataset_hit=csv_file)
    response = client.get(
        reverse("datasetapp:dataset-about-a-dataset", args=[dataset.slug])
    )
    body = response.content.decode()
    assert response.status_code == 200
    assert "downloads-sparkline" in body
    # Pull the JSON literal out of the inline script and verify shape.
    marker = "var data = "
    start = body.index(marker) + len(marker)
    end = body.index(";", start)
    series = json.loads(body[start:end])
    # Seven years of weekly buckets (issue #104).
    assert len(series) == 7 * 52
    assert all(len(point) == 2 for point in series)
    # One hit landed in the most recent week and is reported as a weekly total.
    assert sum(point[1] for point in series) == 1


def test_download_sends_cors_headers(client, dataset, csv_file):
    response = client.get(
        reverse("datasetapp:dataset-download", args=["iris.csv"]),
        HTTP_ORIGIN="https://example.org",
    )
    assert response.status_code == 200
    assert response["Access-Control-Allow-Origin"] == "*"
    assert "Content-Disposition" in response["Access-Control-Expose-Headers"]
    assert response["Cross-Origin-Resource-Policy"] == "cross-origin"
    # A wildcard origin must never be paired with credentials.
    assert "Access-Control-Allow-Credentials" not in response


def test_download_404_still_sends_cors_headers(client, db):
    # Otherwise a cross-origin caller sees an opaque CORS error, not the 404.
    response = client.get(reverse("datasetapp:dataset-download", args=["nope.csv"]))
    assert response.status_code == 404
    assert response["Access-Control-Allow-Origin"] == "*"


def test_download_preflight_returns_204_without_hit(client, dataset, csv_file):
    before = Hit.objects.count()
    response = client.options(
        reverse("datasetapp:dataset-download", args=["iris.csv"]),
        HTTP_ORIGIN="https://example.org",
        HTTP_ACCESS_CONTROL_REQUEST_METHOD="GET",
        HTTP_ACCESS_CONTROL_REQUEST_HEADERS="range",
    )
    assert response.status_code == 204
    assert response["Access-Control-Allow-Origin"] == "*"
    assert response["Access-Control-Allow-Headers"] == "range"
    assert "GET" in response["Access-Control-Allow-Methods"]
    assert Hit.objects.count() == before


def test_html_pages_do_not_send_cors_headers(client, dataset):
    # CORS is scoped to /file/*; the HTML pages stay same-origin only.
    response = client.get(reverse("datasetapp:dataset-home-page"))
    assert response.status_code == 200
    assert "Access-Control-Allow-Origin" not in response
