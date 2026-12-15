"""Training-needs-analysis form («نموذج تحليل الاحتياج») for the company needs pages.

A form document is plain JSON, edited in the B2B dashboard and rendered by the landing as a
multi-step wizard (b2b_sites/sales_academy src/company/needs/*):

    {"schema_version": 1, "title": str, "steps": [
        {"id", "section": "00".."05", "section_title", "title", "subtitle"?, "questions": [
            {"id", "type", "code"?, "label", "hint"?, "required"?, "optional"?, "hidden"?,
             "show_if"?: {"q": <question id>, "in": [<option value>, ...]},
             "options"?: [{"value", "label"}], "other"?: bool, "columns"?: 1..4,
             "rows"?: [{"id", "label", "hint"?, "group"?, "star"?}],
             "max_essential"?: int, "pick"?: int, "min_label"?, "max_label"?, "placeholder"?,
             "body"?: str, "table"?: {"head": [...], "rows": [[...], ...]}, "note"?: str}]}]}

Answers are ``{question_id: value}``:
    text / email / phone / date / textarea -> str
    single -> option value (str); multi -> [option value, ...]
    "other" option -> value "other" plus free text under "<id>_other"
    count_table -> {row_id: int}; importance_matrix -> {row_id: "essential"|"desired"|"no"}
    scale -> int 1..5; rank -> {row_id: 1..pick}
    info -> nothing (display only)

``required`` is enforced only on submit (``final=True``); drafts accept partial answers. The PDF
says the respondent may leave anything blank they cannot answer, so the default template requires
only the contact details and three sizing questions.

Pure code: the same rules run in the landing (src/company/needs/logic.ts) and are pinned by the
shared vectors in tests/fixtures/needs_form_vectors.json.
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from typing import Any

SCHEMA_VERSION = 1
TEMPLATE_KEY = "default"

QUESTION_TYPES = (
    "text",
    "email",
    "phone",
    "date",
    "textarea",
    "single",
    "multi",
    "count_table",
    "importance_matrix",
    "scale",
    "rank",
    "info",
)
CHOICE_TYPES = ("single", "multi")
ROW_TYPES = ("count_table", "importance_matrix", "rank")
IMPORTANCE = ("essential", "desired", "no")
IMPORTANCE_LABELS = {"essential": "أساسي", "desired": "مرغوب", "no": "غير مطلوب"}
OTHER = "other"

ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
VALUE_RE = re.compile(r"^[a-z0-9][a-z0-9_]{0,39}$")  # option values may start with a digit ("100_250")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
SECTIONS = ("00", "01", "02", "03", "04", "05")

MAX_STEPS = 30
MAX_QUESTIONS = 40  # per step
MAX_OPTIONS = 40
MAX_ROWS = 40
MAX_LABEL = 300
MAX_TEXT = 2000  # an answer
MAX_SHORT = 300
MAX_COUNT = 1_000_000


# --------------------------------------------------------------------------- default template


def _o(*pairs: tuple[str, str]) -> list[dict[str, str]]:
    return [{"value": value, "label": label} for value, label in pairs]


def _r(*rows: tuple[str, str] | tuple[str, str, dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for row in rows:
        item: dict[str, Any] = {"id": row[0], "label": row[1]}
        if len(row) > 2:
            item.update(row[2])  # type: ignore[arg-type]
        out.append(item)
    return out


_LMS_USED = {"q": "q1_12", "in": ["yes", "previous"]}

_LEVELS_TABLE = {
    "head": ["المستوى", "ماذا يقيس", "الخيار الأنسب عندما", "المدة التقريبية"],
    "rows": [
        ["مقياس DISC", "الأنماط السلوكية وأسلوب التواصل والعمل",
         "يكون الهدف قياس الفجوات السلوكية وتوجيه التدريب وتحسين العمل الجماعي", "أيام"],
        ["مقياس Birkman", "السلوك المعتاد، والاحتياجات الداخلية، والسلوك تحت الضغط، والاهتمامات المهنية",
         "يكون الهدف تطوير القيادات وبناء خطط تطوير فردية أعمق", "أسابيع"],
        ["مركز تقييم متكامل", "الجدارات عبر تمارين محاكاة ومقابلات سلوكية ومقيّمين متعددين",
         "تُبنى على النتائج قرارات تعيين أو ترقية أو تعاقب لمناصب محددة", "أسابيع إلى أشهر"],
    ],
}

DEFAULT_TEMPLATE: dict[str, Any] = {
    "schema_version": SCHEMA_VERSION,
    "title": "نموذج تحليل الاحتياج",
    "steps": [
        {
            "id": "s00",
            "section": "00",
            "section_title": "بيانات المستجيب",
            "title": "بيانات المستجيب",
            "subtitle": "معلومات التواصل مع الشخص المسؤول عن تعبئة النموذج",
            "questions": [
                {"id": "company", "type": "text", "label": "اسم الشركة", "required": True, "columns": 2},
                {"id": "sector", "type": "text", "label": "القطاع / النشاط", "required": True, "columns": 2},
                {"id": "name", "type": "text", "label": "اسم المستجيب", "required": True, "columns": 2},
                {"id": "job_title", "type": "text", "label": "المسمى الوظيفي", "columns": 2},
                {"id": "email", "type": "email", "label": "البريد الإلكتروني", "required": True, "columns": 2},
                {"id": "phone", "type": "phone", "label": "رقم الجوال", "required": True, "columns": 2},
                {"id": "city", "type": "text", "label": "المدينة / المقر", "columns": 2},
            ],
        },
        {
            "id": "s01a",
            "section": "01",
            "section_title": "الوضع الحالي للشركة ومنظومة التدريب",
            "title": "حجم الشركة وهيكلها",
            "subtitle": "صورة عامة عن حجم الشركة وهيكلها",
            "questions": [
                {"id": "q1_1", "code": "1.1", "type": "single", "label": "إجمالي عدد الموظفين", "required": True,
                 "columns": 3, "options": _o(("lt100", "أقل من 100"), ("100_250", "100 – 250"), ("251_500", "251 – 500"),
                                             ("501_1000", "501 – 1,000"), ("1001_3000", "1,001 – 3,000"),
                                             ("gt3000", "أكثر من 3,000"))},
                {"id": "q1_2", "code": "1.2", "type": "single", "label": "عدد الفروع / المواقع الجغرافية", "columns": 4,
                 "options": _o(("one", "موقع واحد"), ("2_5", "2 – 5 مواقع"), ("6_15", "6 – 15 موقعاً"),
                               ("gt15", "أكثر من 15 موقعاً"))},
                {"id": "q1_3", "code": "1.3", "type": "multi", "label": "الإدارات والأقسام الرئيسية في الشركة",
                 "hint": "يمكن اختيار أكثر من إجابة", "columns": 3, "other": True,
                 "options": _o(("exec", "الإدارة التنفيذية"), ("hr", "الموارد البشرية"), ("finance", "المالية والمحاسبة"),
                               ("sales", "المبيعات"), ("marketing", "التسويق"), ("cs", "خدمة العملاء"),
                               ("ops", "العمليات / الإنتاج"), ("supply", "سلاسل الإمداد والمشتريات"),
                               ("it", "تقنية المعلومات"), ("legal", "الشؤون القانونية والامتثال"),
                               ("quality", "الجودة والسلامة"), ("projects", "المشاريع / الهندسة"))},
                {"id": "q1_4", "code": "1.4", "type": "count_table", "label": "التوزيع التقريبي للموظفين حسب المستوى الوظيفي",
                 "hint": "العدد التقريبي لكل مستوى",
                 "rows": _r(("top", "القيادات العليا", {"hint": "رئيس تنفيذي، نواب، مديرو عموم"}),
                            ("middle", "الإدارة الوسطى", {"hint": "مديرو الإدارات والأقسام"}),
                            ("supervisory", "المستوى الإشرافي", {"hint": "مشرفون، قادة فرق"}),
                            ("specialist", "المستوى التخصصي والفني"),
                            ("frontline", "المستوى التنفيذي / الخط الأمامي", {"hint": "مبيعات، خدمة، تشغيل"}))},
            ],
        },
        {
            "id": "s01b",
            "section": "01",
            "section_title": "الوضع الحالي للشركة ومنظومة التدريب",
            "title": "لغة التدريب والممارسات",
            "questions": [
                {"id": "q1_5", "code": "1.5", "type": "single", "label": "لغة التدريب المفضلة", "columns": 3, "other": True,
                 "options": _o(("ar", "العربية"), ("en", "الإنجليزية"), ("bi", "ثنائي اللغة (عربي وإنجليزي)"))},
                {"id": "q1_6", "code": "1.6", "type": "single", "label": "نسبة الموظفين غير الناطقين بالعربية تقريباً",
                 "optional": True, "columns": 4,
                 "options": _o(("none", "لا يوجد"), ("lt20", "أقل من 20٪"), ("20_50", "20٪ – 50٪"), ("gt50", "أكثر من 50٪"))},
                {"id": "q1_7", "code": "1.7", "type": "single",
                 "label": "ما مرجعية الممارسات الإدارية والمهنية الأكثر استخداماً في شركتكم؟", "columns": 2,
                 "options": _o(("local", "محلية (سعودية) بالأساس"), ("gulf", "خليجية / عربية"),
                               ("global", "عالمية (معايير دولية)"), ("mixed", "مزيج من المحلي والعالمي"))},
                {"id": "q1_8", "code": "1.8", "type": "multi", "label": "أي مما يلي متوفر لديكم حالياً؟",
                 "hint": "يمكن اختيار أكثر من إجابة", "columns": 2,
                 "options": _o(("td_dept", "إدارة تدريب وتطوير مستقلة"), ("annual_plan", "خطة تدريب سنوية معتمدة"),
                               ("job_desc", "وصف وظيفي محدّث لجميع الوظائف"),
                               ("perf_system", "نظام إدارة أداء مرتبط بالتدريب"), ("none", "لا يوجد شيء مما سبق"))},
            ],
        },
        {
            "id": "s01c",
            "section": "01",
            "section_title": "الوضع الحالي للشركة ومنظومة التدريب",
            "title": "التدريب الحالي",
            "questions": [
                {"id": "q1_9", "code": "1.9", "type": "multi", "label": "أنواع التدريب المقدّمة حالياً",
                 "hint": "يمكن اختيار أكثر من إجابة", "columns": 2, "other": True,
                 "options": _o(("inhouse", "حضوري داخل الشركة"), ("external", "حضوري لدى جهات خارجية"),
                               ("live", "افتراضي مباشر (Live Online)"), ("self", "تعلم ذاتي إلكتروني"),
                               ("ojt", "تدريب على رأس العمل"), ("coaching", "كوتشينغ وإرشاد (Mentoring)"),
                               ("certs", "برامج الشهادات المهنية"), ("none", "لا يوجد تدريب منظم حالياً"))},
                {"id": "q1_10", "code": "1.10", "type": "single", "label": "متوسط ساعات التدريب للموظف الواحد سنوياً",
                 "optional": True, "columns": 3,
                 "options": _o(("lt10", "أقل من 10 ساعات"), ("10_20", "10 – 20 ساعة"), ("21_40", "21 – 40 ساعة"),
                               ("gt40", "أكثر من 40 ساعة"), ("unmeasured", "غير مقاس"))},
                {"id": "q1_11", "code": "1.11", "type": "multi", "label": "كيف تقيسون أثر التدريب حالياً؟",
                 "hint": "يمكن اختيار أكثر من إجابة", "columns": 2,
                 "options": _o(("satisfaction", "استبيان رضا المتدربين"), ("prepost", "اختبارات قبلية وبعدية"),
                               ("application", "متابعة تطبيق المهارات في العمل"),
                               ("kpis", "ربط النتائج بمؤشرات الأداء (KPIs)"), ("none", "لا يتم القياس حالياً"))},
            ],
        },
        {
            "id": "s01d",
            "section": "01",
            "section_title": "الوضع الحالي للشركة ومنظومة التدريب",
            "title": "منصة التعلم الحالية",
            "questions": [
                {"id": "q1_12", "code": "1.12", "type": "single", "label": "هل تستخدمون منصة تعلم إلكتروني (LMS) حالياً؟",
                 "required": True, "columns": 3,
                 "options": _o(("yes", "نعم"), ("no", "لا"), ("previous", "استخدمنا منصة سابقاً وتوقفنا"))},
                {"id": "q1_13", "code": "1.13", "type": "text", "label": "اسم المنصة ومدة استخدامها",
                 "placeholder": "مثال: اسم المنصة – منذ سنتين", "show_if": _LMS_USED},
                {"id": "q1_14", "code": "1.14", "type": "single", "label": "متوسط نسبة إكمال الدورات على المنصة",
                 "columns": 3, "show_if": _LMS_USED,
                 "options": _o(("lt30", "أقل من 30٪"), ("30_50", "30٪ – 50٪"), ("51_70", "51٪ – 70٪"),
                               ("gt70", "أكثر من 70٪"), ("unmeasured", "غير مقاسة"))},
                {"id": "q1_15", "code": "1.15", "type": "single", "label": "مستوى تفاعل الموظفين (الدخول والمشاهدات)",
                 "columns": 4, "show_if": _LMS_USED,
                 "options": _o(("high", "مرتفع ومنتظم"), ("medium", "متوسط"), ("low", "ضعيف"), ("unmeasured", "غير مقاس"))},
                {"id": "q1_16", "code": "1.16", "type": "single", "label": "هل كانت المنصة تقيس أثر التدريب على أداء الموظف؟",
                 "columns": 3, "show_if": _LMS_USED,
                 "options": _o(("yes", "نعم، بشكل منهجي"), ("partial", "جزئياً"), ("no", "لا"))},
                {"id": "q1_17", "code": "1.17", "type": "scale", "label": "إلى أي درجة حققت المنصة أهدافكم التدريبية؟",
                 "min_label": "لم تحقق الأهداف", "max_label": "حققتها بالكامل", "show_if": _LMS_USED},
                {"id": "q1_18", "code": "1.18", "type": "multi", "label": "أبرز التحديات التي واجهتموها مع المنصة الحالية",
                 "hint": "يمكن اختيار أكثر من إجابة", "columns": 2, "other": True, "show_if": _LMS_USED,
                 "options": _o(("engagement", "ضعف تفاعل الموظفين"), ("content", "محتوى غير مناسب للاحتياج"),
                               ("reports", "تقارير محدودة أو غير دقيقة"), ("usability", "صعوبة الاستخدام"),
                               ("integration", "عدم التكامل مع أنظمة الشركة"), ("arabic", "ضعف دعم اللغة العربية"),
                               ("upload", "صعوبة رفع المحتوى الداخلي"), ("cost", "ارتفاع التكلفة"))},
                {"id": "q1_19", "code": "1.19", "type": "textarea", "label": "ما السبب الرئيسي للتفكير في منصة جديدة الآن؟",
                 "show_if": _LMS_USED},
            ],
        },
        {
            "id": "s02a",
            "section": "02",
            "section_title": "مواصفات منصة التعلم الإلكتروني (LMS)",
            "title": "المستخدمون والمزايا المطلوبة",
            "subtitle": "المتطلبات التقنية والوظيفية التي تحتاجونها في المنصة",
            "questions": [
                {"id": "q2_1", "code": "2.1", "type": "single", "label": "عدد المستخدمين المتوقع على المنصة في السنة الأولى",
                 "required": True, "columns": 3,
                 "options": _o(("lt100", "أقل من 100"), ("100_500", "100 – 500"), ("501_1000", "501 – 1,000"),
                               ("1001_5000", "1,001 – 5,000"), ("gt5000", "أكثر من 5,000"))},
                {"id": "q2_2", "code": "2.2", "type": "importance_matrix", "label": "حدّد أهمية كل ميزة بالنسبة لكم",
                 "hint": "اختر «أساسي» لخمس مزايا فقط كحد أقصى، حتى تتضح أولوياتكم الفعلية", "max_essential": 5,
                 "note": "★ مزايا متاحة ضمن منصة ماستري",
                 "rows": _r(
                     ("upload", "رفع الدورات الداخلية الخاصة بالشركة",
                      {"hint": "فيديو، ملفات، اختبارات بمحتواكم", "group": "إدارة التدريب الداخلي", "star": True}),
                     ("internal_reports", "تقارير تفصيلية للدورات الداخلية",
                      {"hint": "الحضور، الإكمال، النتائج لكل موظف وإدارة", "group": "إدارة التدريب الداخلي", "star": True}),
                     ("certificates", "إصدار شهادات داخلية بهوية الشركة",
                      {"hint": "تلقائياً عند إتمام الدورة", "group": "إدارة التدريب الداخلي", "star": True}),
                     ("paths", "مسارات وخطط تدريب حسب الإدارة أو المسمى الوظيفي", {"group": "إدارة التدريب الداخلي"}),
                     ("tests", "اختبارات قبلية وبعدية وبنك أسئلة", {"group": "إدارة التدريب الداخلي"}),
                     ("blended", "إدارة التدريب الحضوري والمدمج", {"hint": "التسجيل والحضور", "group": "إدارة التدريب الداخلي"}),
                     ("ai_assistant", "مساعد ذكي داخل التدريب",
                      {"hint": "شرح، إجابة أسئلة المتدرب، تلخيص", "group": "الذكاء الاصطناعي"}),
                     ("ai_paths", "مسارات تعلم مخصصة لكل موظف حسب فجواته", {"group": "الذكاء الاصطناعي"}),
                     ("ai_generate", "توليد الاختبارات والمحتوى بالذكاء الاصطناعي", {"group": "الذكاء الاصطناعي"}),
                     ("ai_mcp", "إدارة العملية التدريبية بالذكاء الاصطناعي (MCP)",
                      {"hint": "إنشاء الخطط والتسجيل واستخراج التقارير بأوامر نصية عبر مساعد ذكي", "group": "الذكاء الاصطناعي"}),
                     ("dashboards", "لوحات متابعة لحظية للإدارة العليا", {"group": "التقارير والإفصاح"}),
                     ("disclosure", "تقارير الإفصاح عن مؤشرات التدريب",
                      {"hint": "ساعات التدريب، نسب الإنجاز، التكلفة لكل موظف", "group": "التقارير والإفصاح"}),
                     ("scheduled", "تقارير مجدولة تُرسل تلقائياً بالبريد", {"group": "التقارير والإفصاح"}),
                     ("rtl", "واجهة عربية كاملة (من اليمين لليسار)", {"group": "تجربة المستخدم والهوية"}),
                     ("mobile", "تطبيق جوال (iOS / Android)", {"group": "تجربة المستخدم والهوية"}),
                     ("white_label", "هوية الشركة البصرية ونطاق خاص (White Label)", {"group": "تجربة المستخدم والهوية"}),
                     ("gamification", "التلعيب (نقاط، شارات، لوحات صدارة)", {"group": "تجربة المستخدم والهوية"}),
                     ("api", "ربط عبر API مع أنظمة الشركة الداخلية", {"group": "التكامل والأمن"}),
                     ("sso", "الدخول الموحد (SSO)", {"hint": "مثل Microsoft / Google", "group": "التكامل والأمن"}),
                     ("meetings", "التكامل مع Microsoft Teams أو Zoom", {"group": "التكامل والأمن"}),
                     ("scorm", "دعم معايير SCORM / xAPI", {"group": "التكامل والأمن"}),
                     ("ksa_hosting", "استضافة البيانات داخل المملكة",
                      {"hint": "التوافق مع نظام حماية البيانات الشخصية", "group": "التكامل والأمن"}),
                 )},
            ],
        },
        {
            "id": "s02b",
            "section": "02",
            "section_title": "مواصفات منصة التعلم الإلكتروني (LMS)",
            "title": "التكامل والاستضافة والإطلاق",
            "questions": [
                {"id": "q2_3", "code": "2.3", "type": "multi",
                 "label": "إذا كان الربط عبر API مطلوباً، ما نوع النظام الداخلي المطلوب الربط معه؟",
                 "hint": "يمكن اختيار أكثر من إجابة", "columns": 3,
                 "options": _o(("hrms", "نظام موارد بشرية (HRMS)"), ("erp", "نظام تخطيط موارد (ERP)"),
                               ("performance", "نظام إدارة الأداء"), ("payroll", "نظام رواتب"),
                               ("inhouse", "نظام مطوّر داخلياً"), ("none", "لا يوجد ربط مطلوب"))},
                {"id": "q2_4", "code": "2.4", "type": "text", "label": "اسم النظام ومزوّده إن وُجد",
                 "placeholder": "مثال: SAP SuccessFactors، Oracle HCM، جسر، ZenHR، نظام داخلي…"},
                {"id": "q2_5", "code": "2.5", "type": "single", "label": "نموذج الاستضافة المفضل", "columns": 2,
                 "options": _o(("saas", "سحابية (SaaS)"), ("private_cloud", "سحابة خاصة بالشركة"),
                               ("on_premise", "على خوادم الشركة (On-Premise)"), ("no_pref", "لا تفضيل محدد"))},
                {"id": "q2_6", "code": "2.6", "type": "single", "label": "متى تحتاجون إطلاق المنصة؟", "columns": 4,
                 "options": _o(("1m", "خلال شهر"), ("1_3m", "خلال 1 – 3 أشهر"), ("3_6m", "خلال 3 – 6 أشهر"),
                               ("tbd", "لم يُحدد بعد"))},
                {"id": "q2_7", "code": "2.7", "type": "textarea", "label": "متطلبات فنية أو أمنية أخرى", "optional": True},
            ],
        },
        {
            "id": "s03a",
            "section": "03",
            "section_title": "مواصفات المحتوى التدريبي",
            "title": "نوع المحتوى ومجالاته",
            "subtitle": "نوع المحتوى ومجالاته وشكله ولغته",
            "questions": [
                {"id": "q3_1", "code": "3.1", "type": "multi", "label": "ما نوع المحتوى الذي تحتاجونه؟",
                 "hint": "يمكن اختيار أكثر من إجابة", "columns": 2,
                 "options": _o(("library", "مكتبة محتوى جاهزة"), ("custom", "محتوى مخصص يُبنى لشركتكم"),
                               ("convert", "تحويل محتواكم الحالي إلى محتوى رقمي"),
                               ("live", "جلسات تدريب مباشرة مكمّلة للمنصة"))},
                {"id": "q3_2", "code": "3.2", "type": "multi", "label": "المجالات المطلوبة",
                 "hint": "يمكن اختيار أكثر من إجابة", "columns": 2, "other": True,
                 "options": _o(("leadership", "القيادة والإدارة"), ("soft", "المهارات الشخصية والسلوكية"),
                               ("sales", "المبيعات وخدمة العملاء"), ("finance", "المالية والمحاسبة"),
                               ("hr", "الموارد البشرية"), ("tech_ai", "التقنية والذكاء الاصطناعي"),
                               ("grc", "الحوكمة والمخاطر والامتثال"), ("hse", "الصحة والسلامة المهنية"),
                               ("onboarding", "تهيئة الموظفين الجدد"), ("sector", "مهارات فنية خاصة بقطاعكم"))},
                {"id": "q3_3", "code": "3.3", "type": "multi", "label": "أشكال المحتوى المفضلة",
                 "hint": "يمكن اختيار أكثر من إجابة", "columns": 3,
                 "options": _o(("micro", "فيديو قصير (تعلم مصغّر)"), ("long", "فيديو تعليمي مطوّل"),
                               ("scorm", "محتوى تفاعلي (SCORM)"), ("sims", "محاكاة وسيناريوهات عملية"),
                               ("infographic", "إنفوجرافيك وأدلة مرجعية"), ("audio", "محتوى صوتي (بودكاست)"))},
                {"id": "q3_4", "code": "3.4", "type": "single", "label": "المدة المفضلة للوحدة التعليمية الواحدة",
                 "columns": 4,
                 "options": _o(("5_10", "5 – 10 دقائق"), ("10_20", "10 – 20 دقيقة"), ("20_45", "20 – 45 دقيقة"),
                               ("gt45", "أكثر من 45 دقيقة"))},
            ],
        },
        {
            "id": "s03b",
            "section": "03",
            "section_title": "مواصفات المحتوى التدريبي",
            "title": "اللغة والتخصيص والاعتماد",
            "questions": [
                {"id": "q3_5", "code": "3.5", "type": "multi", "label": "لغة المحتوى وأسلوبه", "columns": 2,
                 "options": _o(("fusha", "عربي فصيح مبسّط"), ("saudi", "عربي بلهجة سعودية بيضاء"),
                               ("en", "إنجليزي"), ("ar_en_subs", "عربي مع ترجمة نصية إنجليزية"))},
                {"id": "q3_6", "code": "3.6", "type": "single", "label": "إلى أي درجة يجب أن يعكس المحتوى بيئة شركتكم؟",
                 "columns": 3,
                 "options": _o(("general", "محتوى عام يكفي"), ("sector", "أمثلة من قطاعنا"),
                               ("full", "تخصيص كامل بسياساتنا وحالاتنا الواقعية"))},
                {"id": "q3_7", "code": "3.7", "type": "multi", "label": "هل تحتاجون محتوى معتمداً؟",
                 "hint": "يمكن اختيار أكثر من إجابة", "columns": 2,
                 "options": _o(("completion", "شهادات إتمام فقط"), ("cpd", "ساعات تطوير مهني (CPD)"),
                               ("accredited", "اعتماد من جهة مهنية أو حكومية"), ("none", "غير مطلوب"))},
                {"id": "q3_8", "code": "3.8", "type": "single", "label": "هل لديكم محتوى تدريبي داخلي جاهز؟", "columns": 3,
                 "options": _o(("large", "نعم، بكمية كبيرة"), ("limited", "نعم، بكمية محدودة"), ("no", "لا"))},
                {"id": "q3_9", "code": "3.9", "type": "textarea", "label": "إن وُجد، ما نوعه وكميته التقريبية؟",
                 "optional": True, "placeholder": "مثال: 20 عرضاً تقديمياً، 15 فيديو، أدلة إجراءات…",
                 "show_if": {"q": "q3_8", "in": ["large", "limited"]}},
                {"id": "q3_10", "code": "3.10", "type": "text", "label": "عدد الدورات أو الساعات التدريبية المتوقع سنوياً",
                 "optional": True},
            ],
        },
        {
            "id": "s04a",
            "section": "04",
            "section_title": "الاحتياج من مركز التقييم",
            "title": "الفئات المستهدفة وأهداف التقييم",
            "subtitle": "تحديد الهدف من التقييم لاختيار الأداة الأنسب لكم",
            "questions": [
                {"id": "i4_why", "type": "info", "label": "لماذا هذا القسم؟",
                 "body": "تتفاوت أدوات التقييم كثيراً في العمق والمدة والتكلفة. بعض الأهداف تتحقق بمقاييس معيارية مثبتة "
                         "وسريعة التطبيق، وبعضها يتطلب مركز تقييم متكامل. إجاباتكم هنا تساعدنا على اقتراح الأداة التي "
                         "تخدم هدفكم الفعلي، دون مبالغة في الحجم أو التكلفة."},
                {"id": "q4_1", "code": "4.1", "type": "multi", "label": "الفئات المستهدفة بالتقييم",
                 "hint": "يمكن اختيار أكثر من إجابة", "columns": 2, "other": True,
                 "options": _o(("top", "القيادات العليا"), ("middle", "الإدارة الوسطى"),
                               ("supervisors", "المشرفون وقادة الفرق"), ("sales_cs", "موظفو المبيعات وخدمة العملاء"),
                               ("talent", "المواهب والصف الثاني"), ("new_hires", "الموظفون الجدد / المرشحون للتوظيف"),
                               ("all", "جميع الموظفين"))},
                {"id": "q4_2", "code": "4.2", "type": "single", "label": "العدد التقريبي للأفراد المستهدفين بالتقييم",
                 "columns": 4,
                 "options": _o(("lt20", "أقل من 20"), ("20_50", "20 – 50"), ("51_150", "51 – 150"), ("gt150", "أكثر من 150"))},
                {"id": "q4_3", "code": "4.3", "type": "rank", "label": "رتّب أهم 3 أهداف للتقييم",
                 "hint": "اختر 1 للأهم، ثم 2، ثم 3", "pick": 3,
                 "rows": _r(("gaps", "قياس الفجوات في الجدارات لبناء خطة التدريب أو تصحيحها"),
                            ("impact", "قياس أثر التدريب (قبل البرنامج وبعده)"),
                            ("behavior", "فهم الأنماط السلوكية وتحسين التواصل والعمل الجماعي"),
                            ("idp", "بناء خطط تطوير فردية (IDP)"),
                            ("talent", "تنمية المواهب والاحتفاظ بها"),
                            ("replacement", "الإحلال الوظيفي"),
                            ("succession", "التعاقب القيادي وإعداد الصف الثاني"),
                            ("hiring", "دعم قرارات الاختيار والتعيين"),
                            ("promotion", "دعم قرارات الترقية"))},
                {"id": "q4_4", "code": "4.4", "type": "single", "label": "كيف ستُستخدم نتائج التقييم؟", "columns": 1,
                 "options": _o(("development", "للتطوير فقط (خطط تدريب وتطوير)"),
                               ("advisory", "مدخل استرشادي ضمن قرارات وظيفية"),
                               ("decisions", "أساس مباشر لقرارات التعيين أو الترقية أو التعاقب"))},
            ],
        },
        {
            "id": "s04b",
            "section": "04",
            "section_title": "الاحتياج من مركز التقييم",
            "title": "توظيف النتائج والمستوى المناسب",
            "questions": [
                {"id": "q4_5", "code": "4.5", "type": "multi", "label": "أين سيتم توظيف النتائج؟",
                 "hint": "يمكن اختيار أكثر من إجابة", "columns": 2,
                 "options": _o(("annual_plan", "خطة التدريب السنوية"), ("idp", "خطط التطوير الفردية"),
                               ("performance", "نظام إدارة الأداء"), ("talent", "برامج المواهب والتعاقب"),
                               ("hiring", "التوظيف والاختيار"), ("teams", "بناء الفرق وتوزيع الأدوار"))},
                {"id": "q4_6", "code": "4.6", "type": "single",
                 "label": "هل لديكم إطار جدارات معتمد ومعرّف بمؤشرات سلوكية لكل مستوى؟", "columns": 3,
                 "options": _o(("yes", "نعم، معتمد ومطبّق"), ("update", "موجود ويحتاج تحديثاً"), ("none", "لا يوجد"))},
                {"id": "q4_7", "code": "4.7", "type": "single", "label": "متى تحتاجون نتائج التقييم؟", "columns": 4,
                 "options": _o(("weeks", "خلال أسابيع"), ("1_3m", "خلال 1 – 3 أشهر"), ("3_6m", "خلال 3 – 6 أشهر"),
                               ("none", "لا يوجد موعد محدد"))},
                {"id": "q4_8", "code": "4.8", "type": "multi", "label": "أدوات تقييم استخدمتموها سابقاً",
                 "hint": "يمكن اختيار أكثر من إجابة", "columns": 4, "other": True,
                 "options": _o(("disc", "DISC"), ("birkman", "Birkman"), ("mbti", "MBTI"), ("hogan", "Hogan"),
                               ("shl", "SHL"), ("ac", "مركز تقييم متكامل"), ("none", "لم نستخدم أي أداة"))},
                {"id": "i4_levels", "type": "info", "label": "مستويات التقييم: أيها يناسب هدفكم؟", "table": _LEVELS_TABLE,
                 "note": "المدد تقديرية، وتتحدد بعدد المشاركين ونطاق المشروع."},
                {"id": "i4_when", "type": "info", "label": "متى يكون مركز التقييم المتكامل ضرورياً فعلاً؟",
                 "body": "عندما تُتخذ بناءً على النتائج قرارات وظيفية مؤثرة مثل التعيين أو الترقية أو التعاقب القيادي، "
                         "ويتوفر إطار جدارات معتمد بمؤشرات سلوكية واضحة. أما قياس فجوات التدريب وتوجيه خطط التطوير، "
                         "فتكفيه في الغالب المقاييس المعيارية، بوقت وجهد أقل."},
                {"id": "q4_9", "code": "4.9", "type": "single", "label": "بناءً على ما سبق، أي مستوى ترونه أقرب لاحتياجكم الحالي؟",
                 "columns": 2,
                 "options": _o(("scales", "مقاييس سلوكية (DISC و/أو Birkman)"), ("ac", "مركز تقييم متكامل"),
                               ("mix", "مزيج: مقاييس للجميع ومركز تقييم لفئة محدودة"),
                               ("recommend", "نرغب في توصية ماستري بعد دراسة إجاباتنا"))},
                {"id": "q4_10", "code": "4.10", "type": "textarea", "label": "ملاحظات إضافية حول التقييم", "optional": True},
            ],
        },
        {
            "id": "s05",
            "section": "05",
            "section_title": "معلومات ختامية",
            "title": "معلومات ختامية",
            "subtitle": "تساعدنا على تقديم عرض مناسب لإطاركم الزمني والإداري",
            "questions": [
                {"id": "q5_1", "code": "5.1", "type": "single", "label": "من صاحب القرار النهائي في هذا المشروع؟",
                 "columns": 2, "other": True,
                 "options": _o(("ceo", "الرئيس التنفيذي"), ("hr", "مدير الموارد البشرية"),
                               ("td", "مدير التدريب والتطوير"), ("committee", "لجنة مشتركة"))},
                {"id": "q5_2", "code": "5.2", "type": "single", "label": "متى تتوقعون اتخاذ القرار؟", "columns": 4,
                 "options": _o(("2w", "خلال أسبوعين"), ("1m", "خلال شهر"), ("1_3m", "خلال 1 – 3 أشهر"), ("gt3m", "أكثر من 3 أشهر"))},
                {"id": "q5_3", "code": "5.3", "type": "text", "label": "النطاق التقريبي لميزانية المشروع", "optional": True},
                {"id": "q5_4", "code": "5.4", "type": "textarea", "label": "ما الذي يعني نجاح هذا المشروع بالنسبة لكم بعد 12 شهراً؟"},
                {"id": "q5_5", "code": "5.5", "type": "text", "label": "الوقت المناسب لجلسة مناقشة الإجابات (30 – 45 دقيقة)",
                 "placeholder": "اليوم والوقت المقترح"},
            ],
        },
    ],
}

DEFAULT_COPY: dict[str, Any] = {
    "hero_title": "نموذج تحليل الاحتياج",
    "hero_subtitle": "منصة التعلم الإلكتروني • المحتوى التدريبي • مركز التقييم",
    "intro": "يهدف هذا النموذج إلى فهم الوضع الحالي لمنظومة التدريب في شركتكم وتحديد متطلباتكم من منصة التعلم "
             "والمحتوى وأدوات التقييم بدقة، حتى نقدّم لكم حلاً مُصمَّماً على احتياجكم الفعلي، لا حلاً عاماً.",
    "estimated_minutes": "15 – 20",
    "privacy": "تُستخدم المعلومات حصراً لإعداد العرض الفني والمالي، ولا تُشارك مع أي طرف آخر.",
    "thanks_title": "شكراً لوقتكم",
    "thanks": "سيتواصل معكم فريق ماستري أكاديمي لمراجعة الإجابات معاً وتقديم التصور المقترح للمنصة والمحتوى وأدوات التقييم.",
}


def default_template() -> dict[str, Any]:
    return copy.deepcopy(DEFAULT_TEMPLATE)


def default_copy() -> dict[str, Any]:
    return copy.deepcopy(DEFAULT_COPY)


# --------------------------------------------------------------------------- helpers


def live_form(doc: dict[str, Any]) -> dict[str, Any]:
    """The form as the company sees it: steps the admin hid are left out (validation, progress,
    summaries and exports all read this)."""
    return {**doc, "steps": [s for s in doc.get("steps") or [] if isinstance(s, dict) and not s.get("hidden")]}


def questions(doc: dict[str, Any]) -> list[dict[str, Any]]:
    return [q for step in doc.get("steps") or [] for q in step.get("questions") or []]


def question_map(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {q["id"]: q for q in questions(doc) if isinstance(q, dict) and q.get("id")}


def is_visible(question: dict[str, Any], answers: dict[str, Any]) -> bool:
    """Hidden by the admin, or its ``show_if`` condition is not met."""
    if question.get("hidden"):
        return False
    cond = question.get("show_if")
    if not cond:
        return True
    value = answers.get(cond.get("q"))
    wanted = set(cond.get("in") or [])
    if isinstance(value, list):
        return bool(wanted & set(value))
    return value in wanted


def is_answered(question: dict[str, Any], answers: dict[str, Any]) -> bool:
    value = answers.get(question["id"])
    kind = question.get("type")
    if value is None:
        return False
    if kind in ("text", "email", "phone", "date", "textarea", "single"):
        return bool(str(value).strip())
    if kind == "multi":
        return isinstance(value, list) and len(value) > 0
    if kind in ("count_table", "importance_matrix", "rank"):
        return isinstance(value, dict) and any(v not in (None, "") for v in value.values())
    if kind == "scale":
        return isinstance(value, int) and not isinstance(value, bool)
    return False


def step_progress(doc: dict[str, Any], answers: dict[str, Any]) -> list[dict[str, Any]]:
    """Per step: how many of its visible questions have an answer."""
    out = []
    for step in doc.get("steps") or []:
        visible = [q for q in step.get("questions") or [] if q.get("type") != "info" and is_visible(q, answers)]
        done = sum(1 for q in visible if is_answered(q, answers))
        out.append({"id": step["id"], "title": step.get("title"), "answered": done, "total": len(visible)})
    return out


def progress_pct(doc: dict[str, Any], answers: dict[str, Any]) -> int:
    rows = step_progress(doc, answers)
    total = sum(r["total"] for r in rows)
    return round(100 * sum(r["answered"] for r in rows) / total) if total else 0


# --------------------------------------------------------------------------- document validation


@dataclass(frozen=True)
class Issue:
    path: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {"path": self.path, "message": self.message}


def _text_ok(value: Any, limit: int = MAX_LABEL) -> bool:
    return isinstance(value, str) and 0 < len(value.strip()) <= limit


def validate_doc(doc: Any) -> list[Issue]:
    """Structural checks for an edited form (admin). Paths are JSON pointers like /steps/2/questions/0/label."""
    issues: list[Issue] = []
    if not isinstance(doc, dict):
        return [Issue("", "الوثيقة يجب أن تكون كائناً")]
    steps = doc.get("steps")
    if not isinstance(steps, list) or not steps:
        return [Issue("/steps", "يجب أن يحتوي النموذج على خطوة واحدة على الأقل")]
    if len(steps) > MAX_STEPS:
        issues.append(Issue("/steps", f"الحد الأقصى {MAX_STEPS} خطوة"))
    if all(isinstance(s, dict) and s.get("hidden") for s in steps):
        issues.append(Issue("/steps", "اترك خطوة واحدة ظاهرة على الأقل"))
    step_ids: set[str] = set()
    seen: dict[str, str] = {}  # question id -> type, in order (show_if must look back)
    for s, step in enumerate(steps):
        sp = f"/steps/{s}"
        if not isinstance(step, dict):
            issues.append(Issue(sp, "خطوة غير صالحة"))
            continue
        sid = step.get("id")
        if not isinstance(sid, str) or not ID_RE.match(sid):
            issues.append(Issue(f"{sp}/id", "معرّف الخطوة غير صالح"))
        elif sid in step_ids:
            issues.append(Issue(f"{sp}/id", "معرّف الخطوة مكرر"))
        else:
            step_ids.add(sid)
        if step.get("section") not in SECTIONS:
            issues.append(Issue(f"{sp}/section", "القسم يجب أن يكون من 00 إلى 05"))
        if not _text_ok(step.get("title")):
            issues.append(Issue(f"{sp}/title", "عنوان الخطوة مطلوب"))
        qs = step.get("questions")
        if not isinstance(qs, list):
            issues.append(Issue(f"{sp}/questions", "قائمة الأسئلة مطلوبة"))
            continue
        if len(qs) > MAX_QUESTIONS:
            issues.append(Issue(f"{sp}/questions", f"الحد الأقصى {MAX_QUESTIONS} سؤالاً في الخطوة"))
        for i, q in enumerate(qs):
            issues.extend(_validate_question(q, f"{sp}/questions/{i}", seen))
    return issues


def _validate_question(q: Any, qp: str, seen: dict[str, str]) -> list[Issue]:
    issues: list[Issue] = []
    if not isinstance(q, dict):
        return [Issue(qp, "سؤال غير صالح")]
    qid, kind = q.get("id"), q.get("type")
    if not isinstance(qid, str) or not ID_RE.match(qid):
        issues.append(Issue(f"{qp}/id", "معرّف السؤال غير صالح (حروف إنجليزية صغيرة وأرقام و _)"))
    elif qid in seen:
        issues.append(Issue(f"{qp}/id", "معرّف السؤال مكرر"))
    if kind not in QUESTION_TYPES:
        issues.append(Issue(f"{qp}/type", "نوع السؤال غير معروف"))
        return issues
    if not _text_ok(q.get("label")):
        issues.append(Issue(f"{qp}/label", "نص السؤال مطلوب"))
    if kind in CHOICE_TYPES:
        options = q.get("options")
        if not isinstance(options, list) or not options:
            issues.append(Issue(f"{qp}/options", "أضف خياراً واحداً على الأقل"))
        else:
            values: set[str] = set()
            for o, opt in enumerate(options[:MAX_OPTIONS + 1]):
                value = opt.get("value") if isinstance(opt, dict) else None
                if not isinstance(value, str) or not VALUE_RE.match(value) or value == OTHER:
                    issues.append(Issue(f"{qp}/options/{o}/value", "قيمة الخيار غير صالحة"))
                elif value in values:
                    issues.append(Issue(f"{qp}/options/{o}/value", "قيمة الخيار مكررة"))
                else:
                    values.add(value)
                if not _text_ok(opt.get("label") if isinstance(opt, dict) else None):
                    issues.append(Issue(f"{qp}/options/{o}/label", "نص الخيار مطلوب"))
            if len(options) > MAX_OPTIONS:
                issues.append(Issue(f"{qp}/options", f"الحد الأقصى {MAX_OPTIONS} خياراً"))
    if kind in ROW_TYPES:
        rows = q.get("rows")
        if not isinstance(rows, list) or not rows:
            issues.append(Issue(f"{qp}/rows", "أضف بنداً واحداً على الأقل"))
        else:
            ids: set[str] = set()
            for r, row in enumerate(rows[:MAX_ROWS + 1]):
                rid = row.get("id") if isinstance(row, dict) else None
                if not isinstance(rid, str) or not ID_RE.match(rid) or rid in ids:
                    issues.append(Issue(f"{qp}/rows/{r}/id", "معرّف البند غير صالح أو مكرر"))
                else:
                    ids.add(rid)
                if not _text_ok(row.get("label") if isinstance(row, dict) else None):
                    issues.append(Issue(f"{qp}/rows/{r}/label", "نص البند مطلوب"))
            if len(rows) > MAX_ROWS:
                issues.append(Issue(f"{qp}/rows", f"الحد الأقصى {MAX_ROWS} بنداً"))
    if kind == "importance_matrix":
        cap = q.get("max_essential")
        if cap is not None and (not isinstance(cap, int) or isinstance(cap, bool) or cap < 1):
            issues.append(Issue(f"{qp}/max_essential", "الحد الأقصى لـ«أساسي» يجب أن يكون رقماً موجباً"))
    if kind == "rank":
        pick = q.get("pick", 3)
        rows = q.get("rows") if isinstance(q.get("rows"), list) else []
        if not isinstance(pick, int) or isinstance(pick, bool) or not 1 <= pick <= max(1, len(rows)):
            issues.append(Issue(f"{qp}/pick", "عدد الترتيب يجب أن يكون بين 1 وعدد البنود"))
    cond = q.get("show_if")
    if cond is not None:
        if not isinstance(cond, dict) or cond.get("q") not in seen or seen.get(cond.get("q")) not in CHOICE_TYPES:
            issues.append(Issue(f"{qp}/show_if", "شرط الظهور يجب أن يشير إلى سؤال اختيار قبله"))
        elif not isinstance(cond.get("in"), list) or not cond["in"]:
            issues.append(Issue(f"{qp}/show_if/in", "اختر قيمة واحدة على الأقل للشرط"))
    if kind == "info" and q.get("required"):
        issues.append(Issue(f"{qp}/required", "البطاقة التعريفية لا تكون إلزامية"))
    if isinstance(qid, str) and qid not in seen:
        seen[qid] = kind
    return issues


# --------------------------------------------------------------------------- answers


def _clean_text(value: Any, limit: int) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text[:limit] if text else None


def clean_answers(doc: dict[str, Any], answers: Any) -> tuple[dict[str, Any], list[Issue]]:
    """Keeps only answers to questions in ``doc`` with the right shape; reports wrong shapes.

    Answers to hidden / show_if-false questions are kept (the respondent may switch back), but
    never required and left out of summaries."""
    issues: list[Issue] = []
    if not isinstance(answers, dict):
        return {}, [Issue("/answers", "الإجابات يجب أن تكون كائناً")]
    out: dict[str, Any] = {}
    for q in questions(doc):
        qid, kind = q.get("id"), q.get("type")
        if kind == "info" or qid not in answers:
            continue
        value = answers.get(qid)
        path = f"/answers/{qid}"
        if value is None or value == "" or value == [] or value == {}:
            continue
        if kind in ("text", "email", "phone", "date"):
            text = _clean_text(value, MAX_SHORT)
            if text is None:
                continue
            if kind == "email" and not EMAIL_RE.match(text):
                issues.append(Issue(path, "البريد الإلكتروني غير صالح"))
            if kind == "phone" and sum(ch.isdigit() for ch in text) < 7:
                issues.append(Issue(path, "رقم الجوال غير صالح"))
            out[qid] = text
        elif kind == "textarea":
            text = _clean_text(value, MAX_TEXT)
            if text is not None:
                out[qid] = text
        elif kind == "single":
            allowed = {o["value"] for o in q.get("options") or []} | ({OTHER} if q.get("other") else set())
            if not isinstance(value, str) or value not in allowed:
                issues.append(Issue(path, "اختيار غير موجود"))
                continue
            out[qid] = value
        elif kind == "multi":
            allowed = {o["value"] for o in q.get("options") or []} | ({OTHER} if q.get("other") else set())
            if not isinstance(value, list) or any(not isinstance(v, str) or v not in allowed for v in value):
                issues.append(Issue(path, "اختيار غير موجود"))
                continue
            out[qid] = list(dict.fromkeys(value))
        elif kind == "count_table":
            rows = {r["id"] for r in q.get("rows") or []}
            if not isinstance(value, dict):
                issues.append(Issue(path, "صيغة غير صالحة"))
                continue
            cleaned: dict[str, int] = {}
            for rid, count in value.items():
                if rid not in rows or count in (None, ""):
                    continue
                try:
                    number = int(str(count).replace(",", "").strip())
                except ValueError:
                    issues.append(Issue(f"{path}/{rid}", "أدخل رقماً"))
                    continue
                if not 0 <= number <= MAX_COUNT:
                    issues.append(Issue(f"{path}/{rid}", "رقم خارج النطاق"))
                    continue
                cleaned[rid] = number
            if cleaned:
                out[qid] = cleaned
        elif kind == "importance_matrix":
            rows = {r["id"] for r in q.get("rows") or []}
            if not isinstance(value, dict) or any(k not in rows or v not in IMPORTANCE for k, v in value.items()):
                issues.append(Issue(path, "صيغة غير صالحة"))
                continue
            cap = q.get("max_essential")
            if cap and sum(1 for v in value.values() if v == "essential") > cap:
                issues.append(Issue(path, f"اختر «أساسي» لـ{cap} مزايا كحد أقصى"))
            out[qid] = dict(value)
        elif kind == "scale":
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 5:
                issues.append(Issue(path, "اختر رقماً من 1 إلى 5"))
                continue
            out[qid] = value
        elif kind == "rank":
            rows = {r["id"] for r in q.get("rows") or []}
            pick = int(q.get("pick") or 3)
            if not isinstance(value, dict) or any(
                k not in rows or isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= pick for k, v in value.items()
            ):
                issues.append(Issue(path, "صيغة غير صالحة"))
                continue
            if len(set(value.values())) != len(value):
                issues.append(Issue(path, "كل رقم ترتيب يُستخدم مرة واحدة"))
            out[qid] = dict(value)
        other_key = f"{qid}_other"
        if kind in CHOICE_TYPES and q.get("other") and other_key in answers:
            text = _clean_text(answers.get(other_key), MAX_SHORT)
            if text:
                out[other_key] = text
    return out, issues


def missing_required(doc: dict[str, Any], answers: dict[str, Any]) -> list[Issue]:
    issues = []
    for q in questions(doc):
        if q.get("required") and q.get("type") != "info" and is_visible(q, answers) and not is_answered(q, answers):
            issues.append(Issue(f"/answers/{q['id']}", "هذا الحقل مطلوب"))
    return issues


def validate_answers(doc: dict[str, Any], answers: Any, *, final: bool) -> tuple[dict[str, Any], list[Issue]]:
    cleaned, issues = clean_answers(doc, answers)
    if final:
        issues.extend(missing_required(doc, cleaned))
    return cleaned, issues


# --------------------------------------------------------------------------- summary


def _label_of(q: dict[str, Any], value: str, answers: dict[str, Any]) -> str:
    if value == OTHER:
        other = answers.get(f"{q['id']}_other")
        return f"أخرى: {other}" if other else "أخرى"
    return next((o["label"] for o in q.get("options") or [] if o["value"] == value), value)


def answer_text(q: dict[str, Any], answers: dict[str, Any]) -> str | None:
    """One answer as Arabic text (None: not answered)."""
    if not is_answered(q, answers):
        return None
    value = answers[q["id"]]
    kind = q["type"]
    rows = {r["id"]: r["label"] for r in q.get("rows") or []}
    if kind == "single":
        return _label_of(q, value, answers)
    if kind == "multi":
        return "، ".join(_label_of(q, v, answers) for v in value)
    if kind == "count_table":
        return "؛ ".join(f"{rows.get(k, k)}: {v:,}" for k, v in value.items())
    if kind == "importance_matrix":
        parts = []
        for level in ("essential", "desired"):
            names = [rows.get(k, k) for k, v in value.items() if v == level]
            if names:
                parts.append(f"{IMPORTANCE_LABELS[level]}: " + "، ".join(names))
        return " | ".join(parts) or "غير مطلوب للكل"
    if kind == "rank":
        return "، ".join(f"{n}) {rows.get(k, k)}" for k, n in sorted(value.items(), key=lambda kv: kv[1]))
    if kind == "scale":
        return f"{value} / 5"
    return str(value)


def summary_sections(doc: dict[str, Any], answers: dict[str, Any]) -> list[dict[str, Any]]:
    """[{section, title, items: [(label, text)]}] for emails, Bitrix and exports (answered only)."""
    out: list[dict[str, Any]] = []
    for step in doc.get("steps") or []:
        items = []
        for q in step.get("questions") or []:
            if q.get("type") == "info" or not is_visible(q, answers):
                continue
            text = answer_text(q, answers)
            if text is None:
                continue
            label = f"{q['code']} {q['label']}" if q.get("code") else q["label"]
            items.append((label, text))
        if items:
            out.append({"section": step.get("section"), "title": step.get("title"), "items": items})
    return out


def report_sections(doc: dict[str, Any], answers: dict[str, Any]) -> list[dict[str, Any]]:
    """Every visible step with every visible question, answered or not (exports):
    [{step_id, section, title, answered, total, items: [{code, label, value | None, required}]}]."""
    out: list[dict[str, Any]] = []
    for step in live_form(doc)["steps"]:
        items = []
        for q in step.get("questions") or []:
            if q.get("type") == "info" or not is_visible(q, answers):
                continue
            items.append({"code": q.get("code") or "", "label": q.get("label") or "",
                          "value": answer_text(q, answers), "required": bool(q.get("required"))})
        if items:
            out.append({"step_id": step.get("id"), "section": step.get("section"), "title": step.get("title"),
                        "answered": sum(1 for i in items if i["value"] is not None), "total": len(items),
                        "items": items})
    return out


def step_position(doc: dict[str, Any], step_id: str | None) -> dict[str, Any] | None:
    """Where a draft stopped: {id, index (1-based), total, title, section}; None when unknown."""
    steps = live_form(doc)["steps"]
    for i, step in enumerate(steps):
        if step.get("id") == step_id:
            return {"id": step_id, "index": i + 1, "total": len(steps), "title": step.get("title"),
                    "section": step.get("section")}
    if step_id in ("review", "done"):
        return {"id": step_id, "index": len(steps), "total": len(steps), "title": "المراجعة والإرسال", "section": None}
    return None


def summary_text(doc: dict[str, Any], answers: dict[str, Any], *, limit: int = 60000) -> str:
    lines: list[str] = []
    for block in summary_sections(doc, answers):
        lines.append(f"\n■ {block['section']} — {block['title']}")
        lines.extend(f"• {label}: {text}" for label, text in block["items"])
    return "\n".join(lines).strip()[:limit]


__all__ = [
    "DEFAULT_COPY",
    "DEFAULT_TEMPLATE",
    "IMPORTANCE",
    "QUESTION_TYPES",
    "SCHEMA_VERSION",
    "TEMPLATE_KEY",
    "Issue",
    "answer_text",
    "clean_answers",
    "default_copy",
    "default_template",
    "is_visible",
    "live_form",
    "missing_required",
    "progress_pct",
    "question_map",
    "questions",
    "report_sections",
    "step_position",
    "step_progress",
    "summary_sections",
    "summary_text",
    "validate_answers",
    "validate_doc",
]
