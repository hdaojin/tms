"""Resolve authorized notebook resources for document rendering."""

from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit

from bs4 import BeautifulSoup
from django.urls import reverse
from django.utils.html import format_html, format_html_join
from django.utils.text import Truncator

from core.documents import DocumentError, DocumentInput
from core.documents.images import DocumentImages
from core.documents.limits import MAX_CONTENT_BYTES, MAX_METADATA_LENGTH

from .paths import InvalidNotePathError, resolve_repo_relative_path

def local_image_path(src, repo_slug, root, note_path):
    target = urlsplit(src)
    if target.scheme or target.netloc or not target.path or src.startswith("//"):
        return None
    path = unquote(target.path)
    if "\\" in path or ":" in path or any(ord(char) < 32 for char in path):
        raise ValueError
    if path.startswith("/"):
        prefix = f"/notes-files/{repo_slug}/"
        if not path.startswith(prefix):
            raise ValueError
        current_dir, path = "", path[len(prefix) :]
    else:
        current_dir = note_path.parent.relative_to(root).as_posix()
    relative, candidate = resolve_repo_relative_path(root, current_dir, path)
    if any(part.startswith(".") for part in PurePosixPath(relative).parts):
        raise ValueError
    if candidate != root.joinpath(*PurePosixPath(relative).parts) or not candidate.is_file():
        raise ValueError
    return relative, candidate


def _resolve_note_image(src, repo_slug, root, note_path):
    try:
        location = local_image_path(src, repo_slug, root, note_path)
    except InvalidNotePathError as exc:
        raise ValueError from exc
    if location is None:
        return None
    relative, path = location
    return path, reverse("note_asset", kwargs={"repo": repo_slug, "asset_path": relative})


class NoteImages(DocumentImages):
    def __init__(self):
        super().__init__(reserved_bytes=1024 * 1024, reserved_pixels=1_000_000)

    def snapshot(self, entry, repo_slug, root, note_path, issues):
        return self.collect(
            [entry[field] for field in ("note_goal", "note_outline", "note_process")],
            lambda src: _resolve_note_image(src, repo_slug, root, note_path),
            issues,
        )


def build_note_document(note, repo_root, title, metadata):
    """Build a printable snapshot from the authorized note's rendered content."""
    if len(note.html.encode("utf-8")) > MAX_CONTENT_BYTES:
        raise DocumentError("笔记正文超过 PDF 转换大小限制。")
    body = BeautifulSoup(note.html, "html.parser")
    images = DocumentImages()
    refs, _ = images.collect_images(
        body.find_all("img", src=True),
        lambda src: _resolve_note_image(src, note.repo, repo_root, note.source_path),
        [],
    )
    for image in body.find_all("img"):
        if image_id := refs.get(image.get("src")):
            image["src"] = f"tms-asset:{image_id}"
        else:
            caption = (image.get("alt") or "").strip() or "图片"
            image.replace_with(f"［{caption}（未嵌入）］")

    for diagram in body.select("pre.mermaid-pre > .mermaid"):
        code = body.new_tag("code")
        code.string = diagram.get_text()
        diagram.replace_with(code)

    header = ""
    if metadata:
        fields = format_html_join("", "<small>{}：{}</small><br>", metadata)
        header = format_html("<p>{}</p>", fields)
    return DocumentInput(
        title=Truncator(title).chars(MAX_METADATA_LENGTH),
        content=f"{header}{body}",
        content_format="html_fragment",
        assets={image_id: asset for image_id, (asset, _) in images.assets.items()},
    )
