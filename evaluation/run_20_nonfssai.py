import random, sys, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from evaluation.benchmark import load_questions
from evaluation.brevity_experiment import retrieve_chunks
from app.rag.generation.grounded_service import GroundedGenerationService
from app.rag.generation.llm_client import GroundedLLMClient
from evaluation.answer_scoring import score_answer

random.seed(123)
qs = [q for q in load_questions() if "FOOD_SAFETY" not in q.domains]
sample = random.sample(qs, 20)
llm = GroundedLLMClient()
svc = GroundedGenerationService(llm_client=llm)
rows = []
for q in sample:
    try:
        chunks = retrieve_chunks(q.question)
        br = svc.generate_with_prompts(query=q.question, chunks=chunks, query_type="")
        ans = br.answer or ""
        gold = q.raw.get("acceptable_conclusion", "")
        sc = score_answer(ans, gold, q.insufficient_evidence)
        soft = sc.get("answer_correctness", 0.0)
        abst = any(
            m in ans.lower() for m in ["cannot", "not established", "insufficient", "not in the context", "unable"]
        )
        rows.append((q.question_id, q.domains, soft, abst, len(ans), q.question[:60]))
        print(f"{q.question_id} soft={soft:.3f} abst={abst} len={len(ans)} | {q.question[:60]}", flush=True)
    except Exception as e:
        print(f"ERR {q.question_id}: {e}", flush=True)
    time.sleep(1)
avg = sum(r[2] for r in rows) / len(rows)
print(f"\nAVG soft={avg:.3f} n={len(rows)}")
fails = [r for r in rows if r[2] < 0.5]
print(f"FAILURES (<0.5): {len(fails)}")
for r in fails:
    print(f"  {r[0]} {r[1]} soft={r[2]:.3f} {r[5]}")
