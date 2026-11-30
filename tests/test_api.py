"""`/identify` HTTP layer tested with a fake identifier — no model weights."""

from __future__ import annotations

import io
from collections.abc import Sequence
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from traily_ia.api import MAX_PHOTO_BYTES, create_app, file_resolver
from traily_ia.result import IdentificationResult, SpeciesScore

ALTERNATIVES = (
    SpeciesScore("Bellis perennis", 0.91, 0.8, "Pâquerette"),
    SpeciesScore("Leucanthemum vulgare", 0.05, 0.6, "Marguerite"),
    SpeciesScore("Achillea millefolium", 0.03, 0.5, None),
    SpeciesScore("Plantago major", 0.01, 0.4, None),
)


class FakeIdentifier:
    def __init__(self, abstained: bool = False) -> None:
        self.abstained = abstained
        self.seen: list[tuple[tuple[int, int], list[str]]] = []

    def identify(
        self, image: Image.Image, candidates: Sequence[str]
    ) -> IdentificationResult:
        self.seen.append((image.size, list(candidates)))
        best = ALTERNATIVES[0]
        return IdentificationResult(
            species=None if self.abstained else best.species,
            confidence=best.score,
            bbox=None,
            abstained=self.abstained,
            abstain_reason="low_confidence" if self.abstained else None,
            detection_score=0.0,
            image_width=image.width,
            image_height=image.height,
            alternatives=ALTERNATIVES,
            common_name=None if self.abstained else best.common_name,
        )


def jpeg(width: int = 40, height: int = 30) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), "green").save(buf, format="JPEG")
    return buf.getvalue()


@pytest.fixture
def lists_dir(tmp_path: Path) -> Path:
    (tmp_path / "erdre.txt").write_text("Bellis perennis\nPlantago major\n")
    return tmp_path


def client(identifier: FakeIdentifier, lists_dir: Path) -> TestClient:
    return TestClient(
        create_app(lambda: identifier, file_resolver(lists_dir, default_file=None))
    )


def test_identify_returns_species_and_top_three(lists_dir: Path) -> None:
    identifier = FakeIdentifier()

    resp = client(identifier, lists_dir).post(
        "/identify", files={"photo": ("p.jpg", jpeg())}, data={"trail_id": "erdre"}
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["species"] == "Bellis perennis"
    assert body["common_name"] == "Pâquerette"
    assert body["abstained"] is False
    assert [a["species"] for a in body["alternatives"]] == [
        "Bellis perennis",
        "Leucanthemum vulgare",
        "Achillea millefolium",
    ]
    assert identifier.seen == [((40, 30), ["Bellis perennis", "Plantago major"])]


def test_identify_abstains_without_species(lists_dir: Path) -> None:
    resp = client(FakeIdentifier(abstained=True), lists_dir).post(
        "/identify", files={"photo": ("p.jpg", jpeg())}, data={"trail_id": "erdre"}
    )

    body = resp.json()
    assert body["species"] is None
    assert body["abstain_reason"] == "low_confidence"
    assert body["alternatives"][0]["species"] == "Bellis perennis"


@pytest.mark.parametrize(
    ("trail_id", "status"),
    [("unknown-trail", 404), ("../erdre", 422), (None, 404)],
)
def test_identify_rejects_unusable_trail(
    lists_dir: Path, trail_id: str | None, status: int
) -> None:
    form = {"trail_id": trail_id} if trail_id is not None else {}

    resp = client(FakeIdentifier(), lists_dir).post(
        "/identify", files={"photo": ("p.jpg", jpeg())}, data=form
    )

    assert resp.status_code == status


def test_identify_uses_default_list_without_trail(lists_dir: Path) -> None:
    identifier = FakeIdentifier()
    resolver = file_resolver(lists_dir, default_file=lists_dir / "erdre.txt")
    c = TestClient(create_app(lambda: identifier, resolver))

    resp = c.post("/identify", files={"photo": ("p.jpg", jpeg())})

    assert resp.status_code == 200
    assert identifier.seen[0][1] == ["Bellis perennis", "Plantago major"]


@pytest.mark.parametrize(
    ("data", "status"),
    [(b"not an image", 422), (b"x" * (MAX_PHOTO_BYTES + 1), 413)],
)
def test_identify_rejects_bad_photo(lists_dir: Path, data: bytes, status: int) -> None:
    identifier = FakeIdentifier()

    resp = client(identifier, lists_dir).post(
        "/identify", files={"photo": ("p.jpg", data)}, data={"trail_id": "erdre"}
    )

    assert resp.status_code == status
    assert identifier.seen == []


def test_health(lists_dir: Path) -> None:
    assert client(FakeIdentifier(), lists_dir).get("/health").json() == {"status": "ok"}


def test_preload_loads_identifier_at_startup(lists_dir: Path) -> None:
    calls: list[int] = []

    def get_identifier() -> FakeIdentifier:
        calls.append(1)
        return FakeIdentifier()

    app = create_app(get_identifier, file_resolver(lists_dir, None), preload=True)
    with TestClient(app):
        assert calls == [1]
