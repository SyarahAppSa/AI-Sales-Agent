"""محاكاة Claude وMeta وداريجات للاختبار المحلي، بلا اتصال خارجي."""
import json
import re
from types import SimpleNamespace as N

U = N(input_tokens=100, cache_creation_input_tokens=0, cache_read_input_tokens=5000, output_tokens=50)


def msg(d, stop="end_turn"):
    return N(stop_reason=stop, usage=U, content=[N(type="text", text=d if isinstance(d, str) else json.dumps(d, ensure_ascii=False))])


class Claude:
    """يرد على العميل بقواعد بسيطة، وعلى الوكلاء بما في agent."""

    def __init__(self):
        self.agent, self.calls, self.wrong = {}, [], False
        self.messages = N(create=self.create)
        self.beta = N(messages=N(stream=self.stream))

    def with_options(self, **k):
        return self

    async def create(self, **k):
        if "<conversation>" in k["messages"][0]["content"]:
            self.assist = k["messages"][0]["content"]
            return msg({"summary": "يسأل عن رصيده", "reply": "حياك الله، زودنا برقم الشركة.", "check": "رصيد المحفظة"})
        q = k["messages"][0]["content"].split("سؤال العميل الآن:\n")[1]
        r = {"kind": "unknown", "id": "none", "text": "", "reason": "none", "on_topic": True, "lang": "ar"}
        ids = k["output_config"]["format"]["schema"]["properties"]["id"]["enum"]
        if self.wrong:
            pass
        elif "price" in q:
            r |= {"kind": "compose", "id": "price_all", "text": "Plans start at 5 SAR.", "lang": "en"}
        elif "موظف" in q:
            r |= {"kind": "human", "reason": "asked"}
        elif "120" in q:
            r |= {"kind": "compose", "id": "yearly", "text": "عندك 120 مركبة في الباقة البرونزية، يعني 6000 ريال بالسنة. وهذا أوفر لك من الاشتراك الشهري بكثير."}
        elif re.search("شريح", q):
            r |= {"kind": "bank", "id": "chip_what"}
        elif "تطبيق المكيف" in q:
            pass
        elif "ac_new" in ids and "مكيف" in q:
            r |= {"kind": "bank", "id": "ac_new"}
        elif "رد غلط" in q:
            r |= {"kind": "bank", "id": "none"}
        return msg(r)

    def stream(self, **k):
        self.calls.append(k)
        if "20 رسالة" in k["system"]:
            d = {"tests": [{"who": f"عميل {i}", "q": q, "want": "x"} for i, q in enumerate(["وش الشريحة", "عندكم مكيف؟"])]}
        elif "تحكم على ردود" in k["system"]:
            d = {"verdicts": [{"n": 0, "note": "", "ok": True, "gap": False}, {"n": 1, "note": "الجواب ناقص", "ok": False, "gap": True}]}
        else:
            d = self.agent.get("text") if "format" not in k["output_config"] else self.agent.get("json")

        class Ctx:
            async def __aenter__(s):
                return N(get_final_message=s.get)

            async def __aexit__(s, *a):
                return False

            async def get(s):
                return msg(d)
        return Ctx()


def proposal(**k):
    return {"kind": "add", "item_id": "ac_new", "cat": "services", "q": "عندكم صيانة مكيف؟", "a": "نعم، صرنا نوفر صيانة المكيف بـ 90 ريال.", "s": "نعم، صرنا نوفر صيانة المكيف بتسعين ريال.",
            "alt": ["تصلحون المكيف"], "next": ["maintenance"], "expires": None, "reason": "خدمة جديدة", "evidence": "صيانة المكيف بسعر 90 ريال", "risk": "high",
            "brief": "أضفنا صيانة المكيف بـ 90 ريال.", "tests": ["مكيف سيارتي خربان تصلحونه"]} | k
