from pathlib import Path

from conf import BASE_DIR

Path(BASE_DIR / "cookies" / "toutiao_uploader").mkdir(exist_ok=True)

from uploader.toutiao_uploader.main import TOUTIAO_PUBLISH_STRATEGY_IMMEDIATE
from uploader.toutiao_uploader.main import TOUTIAO_PUBLISH_STRATEGY_SCHEDULED
from uploader.toutiao_uploader.main import ToutiaoBaseUploader
from uploader.toutiao_uploader.main import ToutiaoVideo
from uploader.toutiao_uploader.main import cookie_auth
from uploader.toutiao_uploader.main import toutiao_cookie_gen
from uploader.toutiao_uploader.main import toutiao_setup

__all__ = [
    "TOUTIAO_PUBLISH_STRATEGY_IMMEDIATE",
    "TOUTIAO_PUBLISH_STRATEGY_SCHEDULED",
    "ToutiaoBaseUploader",
    "ToutiaoVideo",
    "cookie_auth",
    "toutiao_cookie_gen",
    "toutiao_setup",
]
