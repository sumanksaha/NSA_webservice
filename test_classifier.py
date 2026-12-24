import sys

sys.path.insert(0, ".")
from app.rag.retrieval.legal_query_classifier import classify_legal_query, classify_with_confidence

# Test environment queries
env_queries = [
    "What does the EPA say about water pollution?",
    "Under the Environment Protection Act, what powers does the Central Government have?",
    "What are the air pollution standards under the Air Act?",
    "How does the Water Act regulate discharge of effluents?",
]

# Test municipality queries
muni_queries = [
    "What does the Kolkata Municipal Commissioner say about hawkers?",
    "Under KMC rules, what conditions must a meat shop licence satisfy?",
    "What does the municipal law say about solid waste management?",
    "Under the Urban Local Body rules, what is the procedure for complaint?",
]

print("=== Environment query classification ===")
for q in env_queries:
    result = classify_legal_query(q)
    confidence = classify_with_confidence(q)[1]
    print(f"Query: {q[:60]}...")
    print(f"  -> {result} (confidence: {confidence:.2f})")
    print()

print("=== Municipality query classification ===")
for q in muni_queries:
    result = classify_legal_query(q)
    confidence = classify_with_confidence(q)[1]
    print(f"Query: {q[:60]}...")
    print(f"  -> {result} (confidence: {confidence:.2f})")
    print()
