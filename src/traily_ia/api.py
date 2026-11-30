"""HTTP layer of `/identify` (TRA-50). Called by `server` only, never by mobile.

The core stays framework-free (`pipeline.py`); this module only decodes the
upload, finds the trail's candidate list, calls the pipeline and maps the
result onto the response model.

    uvicorn traily_ia.api:app --host 0.0.0.0 --port 8000

Settings (environment):
- SPECIES_LISTS_DIR: folder of `<trail_id>.txt` candidate lists
  (default `data/species_lists`, built by scripts/build_trail_species.py).
- DEFAULT_SPECIES_FILE: list used when the request has no trail id. Dev only,
  until the app sends the trail of the hike; unset means a trail id is required.
- FRENCH_NAMES_FILE: scientific -> French name JSON (default
  `data/species_lists/french_names.json`), optional.
"""

from __future__ import annotations

import io
import os
import re
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Protocol

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import BaseModel

from traily_ia.pipeline import DEFAULT_CONFIDENCE_THRESHOLD, build_default_pipeline
from traily_ia.result import AbstainReason, IdentificationResult
from traily_ia.species import load_species_file
from traily_ia.trail_species.vernacular import load_french_names

# Larger than any phone photo the app sends (compressed to 1920 px).
MAX_PHOTO_BYTES = 10 * 1024 * 1024
# How many ranked candidates the response carries.
MAX_ALTERNATIVES = 3
# Trail ids become file names: refuse anything that could leave the folder.
TRAIL_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class Identifier(Protocol):
    """What the API needs from `IdentificationPipeline`."""

    def identify(
        self, image: Image.Image, candidates: Sequence[str]
    ) -> IdentificationResult: ...


CandidateResolver = Callable[[str | None], list[str] | None]


class Alternative(BaseModel):
    species: str
    common_name: str | None
    score: float
    # Raw photo/name cosine, independent of the other candidates.
    similarity: float | None


class IdentifyResponse(BaseModel):
    """`species` is None when the AI abstains: it never guesses. The best
    proposal is still in `alternatives[0]` for the player and moderation."""

    species: str | None
    common_name: str | None
    confidence: float
    abstained: bool
    abstain_reason: AbstainReason | None
    alternatives: list[Alternative]


def to_response(result: IdentificationResult) -> IdentifyResponse:
    return IdentifyResponse(
        species=result.species,
        common_name=result.common_name,
        confidence=result.confidence,
        abstained=result.abstained,
        abstain_reason=result.abstain_reason,
        alternatives=[
            Alternative(
                species=a.species,
                common_name=a.common_name,
                score=a.score,
                similarity=a.similarity,
            )
            for a in result.alternatives[:MAX_ALTERNATIVES]
        ],
    )


def file_resolver(lists_dir: Path, default_file: Path | None) -> CandidateResolver:
    """Candidates of a trail from `<lists_dir>/<trail_id>.txt`; None if unknown."""

    def resolve(trail_id: str | None) -> list[str] | None:
        if trail_id is None:
            return load_species_file(default_file) if default_file else None
        path = lists_dir / f"{trail_id}.txt"
        return load_species_file(path) if path.is_file() else None

    return resolve


def decode_photo(data: bytes) -> Image.Image:
    try:
        with Image.open(io.BytesIO(data)) as img:
            return ImageOps.exif_transpose(img).convert("RGB")
    except (UnidentifiedImageError, OSError) as err:
        raise HTTPException(422, "photo is not a readable image") from err


def create_app(
    get_identifier: Callable[[], Identifier],
    resolve: CandidateResolver,
    *,
    preload: bool = False,
) -> FastAPI:
    """`preload` loads the model at startup, before the first request: loading
    takes about a minute on CPU, longer than `server`'s call timeout. Tests
    leave it off and pass a fake."""

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if preload:
            get_identifier()
        yield

    app = FastAPI(title="Traily IA", lifespan=lifespan)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/identify")
    def identify(
        photo: Annotated[UploadFile, File()],
        trail_id: Annotated[str | None, Form()] = None,
    ) -> IdentifyResponse:
        if trail_id is not None and not TRAIL_ID_PATTERN.match(trail_id):
            raise HTTPException(422, "invalid trail_id")
        candidates = resolve(trail_id)
        if not candidates:
            raise HTTPException(404, "no species list for this trail")

        data = photo.file.read(MAX_PHOTO_BYTES + 1)
        if len(data) > MAX_PHOTO_BYTES:
            raise HTTPException(413, "photo larger than 10 MiB")
        result = get_identifier().identify(decode_photo(data), candidates)
        return to_response(result)

    return app


def _default_app() -> FastAPI:
    lists_dir = Path(os.environ.get("SPECIES_LISTS_DIR", "data/species_lists"))
    default_file = os.environ.get("DEFAULT_SPECIES_FILE")
    names_file = Path(
        os.environ.get("FRENCH_NAMES_FILE", "data/species_lists/french_names.json")
    )

    pipeline: list[Identifier] = []

    def get_identifier() -> Identifier:
        # Loaded once, at startup (preload=True below).
        if not pipeline:
            names = load_french_names(names_file) if names_file.is_file() else {}
            pipeline.append(
                build_default_pipeline(
                    confidence_threshold=DEFAULT_CONFIDENCE_THRESHOLD,
                    common_names=names,
                )
            )
        return pipeline[0]

    return create_app(
        get_identifier,
        file_resolver(lists_dir, Path(default_file) if default_file else None),
        preload=True,
    )


app = _default_app()
