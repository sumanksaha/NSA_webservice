import json, sys, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from evaluation.brevity_experiment import retrieve_chunks
from app.rag.generation.grounded_service import GroundedGenerationService
from app.rag.generation.llm_client import GroundedLLMClient
from evaluation.answer_scoring import score_answer

QUESTIONS = [
    "What does KMC section 45 say about trade licences?",
    "Kolkata Municipal Corporation building bye-laws",
    "Municipal commissioner powers under the act",
    "ULB solid waste management rules",
    "Ward committee election procedure",
    "Civic body property tax assessment",
    "Municipal corporation drainage bylaws",
    "Councillor responsibilities in the ward",
    "What does the EPA say about water pollution?",
    "Under the Environment Protection Act, what powers does the Central Government have?",
    "What are the air pollution standards under the Air Act?",
    "How does the Water Act regulate discharge of effluents?",
    "What is the procedure for complaint under ULB rules?",
    "Municipal law on solid waste management",
    "KMC meat shop licence conditions",
]

llm = GroundedLLMClient()
svc = GroundedGenerationService(llm_client=llm)
rows = []
for q in QUESTIONS:
    try:
        chunks = retrieve_chunks(q)
        br = svc.generate_with_prompts(query=q, chunks=chunks, query_type="")
        ans = br.answer or ""
        sc = score_answer(ans, "", False)
        rows.append((q, len(ans), sc.get("answer_correctness", 0.0), len(chunks)))
        print(
            f"{q[:60]:60s} | len={len(ans):4d} soft={sc.get('answer_correctness', 0.0):.3f} chunks={len(chunks)}",
            flush=True,
        )
    except Exception as e:
        print(f"ERR {q}: {e}", flush=True)
    time.sleep(1)
print("\nAVG soft:", sum(r[2] for r in rows) / len(rows))
