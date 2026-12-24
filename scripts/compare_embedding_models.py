"""Compare embedding models on Arabic slide <-> speech linking.

Run inside the app container (it needs internet to download the models):
    docker compose exec slidedec python scripts/compare_embedding_models.py

Each slide is a paragraph from an Arabic lecture; each query is a sentence a
lecturer could say about it. A model is right when the query's most similar
slide is the one it was written for. The data set is tiny, so treat the result
as a sanity check, not a benchmark.
"""
import sys
import numpy as np
from sentence_transformers import SentenceTransformer

SLIDES = {
    "opportunity": "التعرف على الفرص فرصة العمل هي حاجة او رغبة لدى المستهلك يمكن تلبيتها عن طريق عمل جديد. الحاجة شيء يجب أن يمتلكه الناس للبقاء مثل الماء أو الطعام أو الملابس أو المأوى اما الرغبة فهي منتج أو خدمة غير ضرورية.",
    "problems": "المشاكل والتغييرات بدأت العديد من الشركات المعروفة لأن أحد رواد الأعمال أراد حل مشكلة ما. التغيير في القوانين والعادات الاجتماعية والتوجهات المحلية والعالمية وحتى الطقس ينتج من احتياجات أو رغبات لا يوفرها أحد.",
    "business_model": "قد يكون النموذج الأولي جاهز للتقديم للمستثمرين لكن لا يساوي شيئا إذا لم يكن لديك نموذج أعمال يوضح ما يفعله منتجك وكيف يضيف قيمة للعملاء والشركة وكيف تكسب الشركة الأموال.",
    "three_parts": "يتكون نموذج العمل من ثلاثة أجزاء: ما يتعلق بتصميم وتصنيع المنتج، وما يتعلق ببيع المنتج من إيجاد العملاء المناسبين حتى التوزيع، وما يتعلق بكيفية دفع العميل وكيف تجني الشركة المال.",
    "operating_plan": "خطة العمل التشغيلية فيها تفاصيل أكتر تفيد المستثمر وتوضح إزاي الشركة هتحقق أهدافها وإزاي تحدد التكاليف الأولية وإيه نوع الربح اللي متوقعه.",
}
QUERIES = [
    ("opportunity", "يعني الفرصة ببساطة هي إني ألاقي حاجة الناس محتاجاها أو عايزاها وأعمل مشروع يلبيها"),
    ("opportunity", "الفرق بين الحاجة والرغبة إن الحاجة ضرورية زي الأكل والمية والمأوى"),
    ("opportunity", "الرغبة حاجة الناس بتحبها بس مش لازم عشان يعيشوا"),
    ("problems", "أغلب الشركات الكبيرة بدأت لأن حد حب يحل مشكلة موجودة قدامه"),
    ("problems", "القوانين والعادات والطقس لما تتغير بتخلق فرص جديدة"),
    ("problems", "ممكن المشكلة تكون حاجة انت شايفها عند الناس حواليك"),
    ("business_model", "مينفعش أروح للمستثمر بالنموذج الأولي بس من غير ما أشرح هكسب منه إزاي"),
    ("business_model", "نموذج الأعمال هو الشكل اللي بيوضح الشركة بتشتغل إزاي وبتعمل فلوس منين"),
    ("business_model", "لازم نقول إيه القيمة اللي المنتج بيضيفها للعميل"),
    ("three_parts", "نموذج العمل ليه تلات حاجات: التصنيع والتصميم، والبيع والتوزيع، والدفع"),
    ("three_parts", "الجزء التاني بيتكلم عن إزاي ألاقي العملاء المناسبين وأوصل لهم المنتج"),
    ("three_parts", "العميل هيدفع إزاي والشركة هتكسب منين، ده الجزء التالت"),
    ("operating_plan", "الخطة التشغيلية فيها تفاصيل أكتر للمستثمر"),
    ("operating_plan", "لازم أحسب التكاليف الأولية وأعرف الربح المتوقع كام"),
    ("operating_plan", "هنوضح الشركة هتحقق أهدافها إزاي خطوة بخطوة"),
]


def accuracy(model_name):
    model = SentenceTransformer(model_name)
    names = list(SLIDES)
    slide_vecs = model.encode([SLIDES[n] for n in names], normalize_embeddings=True)
    query_vecs = model.encode([q for _, q in QUERIES], normalize_embeddings=True)
    best = np.argmax(query_vecs @ slide_vecs.T, axis=1)
    hits = sum(names[b] == want for b, (want, _) in zip(best, QUERIES))
    return hits, len(QUERIES)


if __name__ == "__main__":
    models = sys.argv[1:] or ["all-MiniLM-L6-v2", "paraphrase-multilingual-MiniLM-L12-v2"]
    for name in models:
        hits, total = accuracy(name)
        print(f"{name:45s} {hits}/{total} correct ({hits / total:.0%})")
