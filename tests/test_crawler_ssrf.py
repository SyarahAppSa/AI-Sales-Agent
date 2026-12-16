"""حارس SSRF في الزاحف: يرفض غير http/https والعناوين الداخلية، ويتحقق من كل قفزة تحويل.

يستخدم عناوين IP حرفية (لا يحتاج شبكة/DNS حقيقيًا) + عميل HTTP وهمي للتحويلات."""
import httpx
import pytest

from mandoob.discovery.crawler import BlockedURL, Crawler, url_is_safe


def test_url_is_safe_rejects_internal_and_nonhttp():
    # عامة — مقبولة (عنوان حرفي، بلا DNS)
    assert url_is_safe("http://8.8.8.8/") is True
    assert url_is_safe("https://1.1.1.1/path") is True
    # داخلية/خاصة/حلقية/link-local — مرفوضة
    assert url_is_safe("http://127.0.0.1/") is False
    assert url_is_safe("http://10.0.0.5/") is False
    assert url_is_safe("http://192.168.1.1/") is False
    assert url_is_safe("http://172.16.0.9/") is False
    assert url_is_safe("http://169.254.169.254/latest/meta-data/") is False   # ميتاداتا السحابة
    assert url_is_safe("http://[::1]/") is False
    assert url_is_safe("http://0.0.0.0/") is False
    # مخطّطات غير http(s) — مرفوضة
    assert url_is_safe("ftp://8.8.8.8/") is False
    assert url_is_safe("file:///etc/passwd") is False
    assert url_is_safe("gopher://8.8.8.8/") is False
    # بلا مضيف
    assert url_is_safe("http:///nohost") is False


class _FakeHTTP:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls: list[str] = []

    def get(self, url):
        self.calls.append(url)
        return self._responses.pop(0)


def test_safe_get_blocks_redirect_to_internal():
    """رابط عام يُعاد توجيهه لعنوان ميتاداتا داخلي ⇒ يُحظر عند القفزة الثانية."""
    redirect = httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data/"})
    fake = _FakeHTTP([redirect])
    c = Crawler(http=fake)
    with pytest.raises(BlockedURL):
        c._safe_get("http://8.8.8.8/")
    # نُفّذت قفزة واحدة فقط (العامة)، ثم حُظرت الداخلية قبل جلبها
    assert fake.calls == ["http://8.8.8.8/"]


def test_safe_get_blocks_internal_before_any_request():
    """عنوان داخلي مباشر يُرفض قبل أي طلب شبكي."""
    fake = _FakeHTTP([])
    c = Crawler(http=fake)
    with pytest.raises(BlockedURL):
        c._safe_get("http://127.0.0.1:8080/admin")
    assert fake.calls == []            # لم يُرسل أي طلب


def test_safe_get_follows_safe_redirect_and_returns():
    """تحويل بين عنوانين عامين يُتبع ويُعاد الرد النهائي."""
    hop = httpx.Response(301, headers={"location": "https://1.1.1.1/final"})
    final = httpx.Response(200, text="ok", headers={"content-type": "text/html"})
    fake = _FakeHTTP([hop, final])
    c = Crawler(http=fake)
    r = c._safe_get("http://8.8.8.8/")
    assert r.status_code == 200 and r.text == "ok"
    assert fake.calls == ["http://8.8.8.8/", "https://1.1.1.1/final"]
