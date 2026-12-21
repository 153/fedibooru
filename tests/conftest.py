import io
import os
import random
import re
import tempfile

# Set before fedibooru is imported anywhere.
_tmp = tempfile.mkdtemp(prefix="fedibooru-test-")
os.environ.update({
    "FEDIBOORU_CONFIG": os.path.join(_tmp, "none.toml"),
    "FEDIBOORU_DB": os.path.join(_tmp, "test.db"),
    "FEDIBOORU_FILES": os.path.join(_tmp, "files"),
    "FEDIBOORU_BASE_URL": "http://testserver",
    "FEDIBOORU_SECRET": "test-secret",
    "FEDIBOORU_DELIVERY": "0",
    "FEDIBOORU_CAPTCHA": "0",
    "FEDIBOORU_NEW_ACCOUNT_HOURS": "0",            # every account here is new; test_new_accounts turns it on
    "FEDIBOORU_BOORUS_PER_DAY": "100",
    "FEDIBOORU_MAX_RATING": "explicit",
})

import pytest  # noqa: E402
from PIL import Image  # noqa: E402


def csrf_of(html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m, "no csrf token in page"
    return m.group(1)


def picture(kind="PNG", size=(64, 48), **options) -> bytes:
    """A new picture each time."""
    img = Image.new("RGB", size, tuple(random.randrange(256) for _ in range(3)))
    for _ in range(20):
        img.putpixel((random.randrange(size[0]), random.randrange(size[1])), tuple(random.randrange(256) for _ in range(3)))
    buf = io.BytesIO()
    img.save(buf, kind, **options)
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _reset_limits():
    from fedibooru import ratelimit
    for limiter in vars(ratelimit).values():
        if isinstance(limiter, ratelimit.Limiter):
            limiter.clear()
