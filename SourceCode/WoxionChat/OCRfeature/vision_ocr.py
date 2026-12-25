"""Read page images with the vision model behind the LLM proxy."""

import base64
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from itertools import islice

import pypdfium2
import requests
from PIL import Image, ImageOps, ImageSequence, UnidentifiedImageError
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from agenticRAG.config import get_settings

# The upload request waits for the result: measured 1.7 s per dense page, so about 6 minutes.
MAX_PAGES = 200
PARALLEL_PAGES = 12
# Longest side: about 200 dpi for an A4 page.
MAX_IMAGE_SIDE = 2300
MAX_OUTPUT_TOKENS = 8000

_PROMPT = (
    "Chép lại chính xác toàn bộ văn bản trong ảnh thành Markdown. Giữ nguyên ngôn ngữ, dấu, con số, "
    "tiêu đề, danh sách và bảng. Không dịch, không tóm tắt, không tự thêm nội dung. "
    "Chữ không đọc được thì ghi [không đọc được]. Chỉ trả về Markdown; "
    "nếu ảnh không có chữ thì trả về đúng một từ: EMPTY"
)


def _image_pages(content: bytes) -> Iterator[Image.Image]:
    try:
        with Image.open(BytesIO(content)) as image:
            for frame in ImageSequence.Iterator(image):  # a TIFF can hold several pages
                yield ImageOps.exif_transpose(frame).convert("RGB")  # phones store photos rotated
    except UnidentifiedImageError as error:
        raise ValueError("Tệp ảnh bị hỏng hoặc không đúng định dạng.") from error


def _open_pdf(content: bytes) -> pypdfium2.PdfDocument:
    try:
        return pypdfium2.PdfDocument(content)
    except pypdfium2.PdfiumError as error:
        raise ValueError("Tệp PDF bị hỏng hoặc có mật khẩu.") from error


def count_pdf_pages(content: bytes) -> int:
    with _open_pdf(content) as document:
        return len(document)


def _pdf_pages(content: bytes) -> Iterator[Image.Image]:
    with _open_pdf(content) as document:
        for page in document:
            yield page.render(scale=MAX_IMAGE_SIDE / max(page.get_size())).to_pil().convert("RGB")


def _read_page(session: requests.Session, image: Image.Image) -> str:
    settings = get_settings()
    image.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
    buffer = BytesIO()
    image.save(buffer, "PNG")
    data_url = "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()
    response = session.post(
        f"{settings.PROXY_BASE_URL.rstrip('/')}/chat/completions",
        headers={"Authorization": f"Bearer {settings.PROXY_API_KEY}"},
        json={
            "model": settings.PROXY_MODEL,
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": data_url}},
                {"type": "text", "text": _PROMPT},
            ]}],
            "temperature": 0,
            "max_tokens": MAX_OUTPUT_TOKENS,
            "chat_template_kwargs": {"enable_thinking": False},
        },
        timeout=180,
    )
    response.raise_for_status()
    choice = response.json()["choices"][0]
    if choice["finish_reason"] == "length":
        raise ValueError("Trang có quá nhiều chữ, hoặc mô hình bị lặp khi đọc ảnh.")
    text = choice["message"]["content"].strip()
    if text.startswith("```") and text.endswith("```"):
        text = text.split("\n", 1)[-1].removesuffix("```").strip()
    return "" if text == "EMPTY" else text


def _read_pages(pages: Iterator[Image.Image]) -> list[str]:
    session = requests.Session()
    retry = Retry(total=3, backoff_factor=1, status_forcelist=(429, 502, 503, 504), allowed_methods=None)
    for scheme in ("http://", "https://"):
        session.mount(scheme, HTTPAdapter(max_retries=retry))
    texts: list[str] = []
    with session, ThreadPoolExecutor(max_workers=PARALLEL_PAGES) as executor:
        # In batches: rendered pages are large, so never hold a whole document in memory.
        while batch := list(islice(pages, PARALLEL_PAGES)):
            if len(texts) + len(batch) > MAX_PAGES:
                raise ValueError(f"Chỉ đọc được tối đa {MAX_PAGES} trang bằng cách này. Hãy tách tệp.")
            texts += executor.map(lambda page: _read_page(session, page), batch)
    return texts


def read_image(content: bytes) -> list[str]:
    """Markdown of each page of an image file."""
    return _read_pages(_image_pages(content))


def read_pdf(content: bytes) -> list[str]:
    """Markdown of each page of a PDF."""
    return _read_pages(_pdf_pages(content))
