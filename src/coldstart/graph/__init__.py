"""Component 8: orchestration. One LangGraph StateGraph runs a scheduled RUN end to end:
sync -> safeguards -> followups -> source -> intake -> compose -> tailor -> approve -> send -> report,
checkpointed in data/graph.db (thread id = date + RUN number, so a re-run never redoes finished nodes).
Every node reuses the existing component code; none of the logic lives here."""
