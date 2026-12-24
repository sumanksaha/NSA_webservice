import sys

sys.path.insert(0, ".")
from app.rag.query_type_registry import REGISTRY, resolve, CLASSIFIER_TARGETS, BUDGETS, DIRECTIVES

print("environment in CLASSIFIER_TARGETS:", "environment" in CLASSIFIER_TARGETS)
print("municipal in CLASSIFIER_TARGETS:", "municipal" in CLASSIFIER_TARGETS)
print("environment in BUDGETS:", "environment" in BUDGETS)
print("municipal in BUDGETS:", "municipal" in BUDGETS)
print("environment in DIRECTIVES:", "environment" in DIRECTIVES)
print("municipal in DIRECTIVES:", "municipal" in DIRECTIVES)
print("resolve environment:", resolve("environment"))
print("resolve municipal:", resolve("municipal"))
print()
print("environment spec:", REGISTRY.get("environment"))
print("municipal spec:", REGISTRY.get("municipal"))
