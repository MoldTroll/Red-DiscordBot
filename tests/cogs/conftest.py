import errno
import sys

import pytest


@pytest.fixture
def supports_acl_change(tmp_path):
    from redbot.cogs.voicechat import configure

    if sys.platform not in ("linux", "win32"):
        pytest.skip("이 플랫폼에서는 ACL을 보존하는 설정 변경을 지원하지 않습니다.")
    try:
        configure._access_acl(tmp_path)
    except OSError as exc:
        if sys.platform == "linux" and exc.errno == errno.EOPNOTSUPP:
            pytest.skip("테스트 파일시스템에서 POSIX ACL 조회를 지원하지 않습니다.")
        raise
