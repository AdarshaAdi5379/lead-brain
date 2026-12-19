from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Callable, Optional

from src.storage.artifacts import ArtifactStore


def upload_visual_screenshots(
    visual_dict: dict[str, Any],
    *,
    workspace_id: str,
    lead_url: str,
    artifact_store: ArtifactStore,
    stage_upload: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """Upload generated desktop/mobile screenshot PNGs to ``artifact_store``.

    Returns an updated shallow-copied ``visual_dict`` whose page dicts hold
    relative artifact keys (suitable for R2/S3 signed URL generation), and
    unlinks local temporary PNGs immediately once uploaded.
    """
    updated = dict(visual_dict)
    raw_pages = list(visual_dict.get("pages") or [])
    url_hash = hashlib.sha256((lead_url or "lead").encode("utf-8")).hexdigest()[:16]

    migrated_pages: list[dict[str, Any]] = []
    for raw_page in raw_pages:
        page = dict(raw_page)
        for field_name in ("screenshot_path", "mobile_screenshot_path"):
            raw_path = page.get(field_name)
            if not raw_path:
                continue
            local_path = Path(str(raw_path))
            if not local_path.is_file():
                continue
            image_bytes = local_path.read_bytes()
            image_hash = hashlib.sha256(image_bytes).hexdigest()
            artifact_key = f"workspaces/{workspace_id}/screenshots/{url_hash}/{image_hash}.png"
            if stage_upload is not None:
                stage_upload(artifact_key)
            artifact_store.save_bytes(
                artifact_key,
                image_bytes,
                content_type="image/png",
            )
            page[field_name] = artifact_key
            try:
                local_path.unlink(missing_ok=True)
            except OSError:
                pass
        migrated_pages.append(page)

    updated["pages"] = migrated_pages
    return updated
