"""THE POLICY LOOP (Boris 2026-12-02: "build a LangGraph agent that learns how to select and develop several search areas
through the entire round ... The miner decides where the next 480 slots go. LangGraph decides which search policy earns
a place in the miner").

Across rounds, one cycle per revealed round:
  capture  -> diagnose -> propose -> run on C -> review -> (approval) -> promote -> observe
* capture.py  code: the round frozen (the improvement daemon's start / results records, the trial store's score curve
              with the minute-5 checkpoint, the opening lineage) and joined with the published scores: our final score
              minus the best competing miner's (Miracle is ours and never a competitor) -- the loop's measure.
* graph.py    the LangGraph state graph: durable (SQLite checkpoints), one thread per cycle with a stable id, model
              steps as sa_auto sessions (claude-opus-5-5, effort high, separate sessions, the governor's model budget),
              an approval interrupt before anything is promoted. Code never restarts the miner: an approved policy
              becomes a loader that is armed only by an operator after a submission.
"""
