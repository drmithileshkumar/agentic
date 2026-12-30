import Lean.Elab.Frontend
import Mathlib

/-! Run `lake test` to check each candidate in a fresh Mathlib environment. -/

open Lean

private structure Candidate where
  id : String
  name : String
  statement : String
  proof : String
  verified : Bool
  deriving FromJson

set_option maxHeartbeats 0 in
-- Each candidate gets its own heartbeat budget in Elab.process.
run_cmd do
  let path := "problems/candidates.jsonl"
  let lines ← IO.FS.lines path
  if lines.isEmpty then throwError "Empty candidate manifest"
  let base ← getEnv
  -- Unqualified names such as X, π and n! can otherwise become extra parameters.
  let opts := ({} : Options).setBool `autoImplicit false
  let mut ids : Std.HashSet String := {}
  let mut proofs := 0
  for line in lines, i in [1:lines.size + 1] do
    let c ← match Json.parse line >>= fromJson? (α := Candidate) with
      | .ok c => pure c
      | .error err => throwError m!"{path}:{i} invalid candidate JSON: {err}"
    let label := s!"{path}:{i} {c.name} ({c.id})"
    if c.id.isEmpty || ids.contains c.id then
      logError m!"{label} missing or duplicate ID"
    ids := ids.insert c.id
    if c.verified && c.proof.trimAscii.isEmpty then
      logError m!"{label} marked verified without a proof"
    let proof := if c.proof.isEmpty then "by sorry" else c.proof
    -- Always start from the same imports. Different sources reuse theorem names.
    let (env, messages) ← Elab.process s!"{c.statement} := {proof}" base opts label
    for msg in messages.toList do
      if msg.severity == .error || (!c.proof.isEmpty && msg.data.kind == `hasSorry) then
        logError m!"{label} at {msg.pos.line}:{msg.pos.column} {msg.data}"
    if messages.hasErrors then continue
    let some (_, .thmInfo thm) := env.constants.map₂.toList.find? fun (name, ci) =>
        ci.isTheorem && !base.contains name
      | logError m!"{label} expected a theorem"
        continue
    if thm.type.hasSorry then
      logError m!"{label} placeholder in statement"
    if !c.proof.isEmpty then proofs := proofs + 1
  unless ← MonadLog.hasErrors do
    logInfo m!"Checked {lines.size} statements and {proofs} supplied proofs"
