import Std

namespace ManiMind.RequestAdmission

structure Ledger where
  sends : Nat
  unresolved : Bool
deriving DecidableEq, Repr

inductive Event where
  | request (validExactCache : Bool)
  | responseUnknown
  | settleCost
  | executionResolved
deriving DecidableEq, Repr

def step (ledger : Ledger) : Event → Ledger
  | .request validExactCache =>
    if validExactCache then ledger
    else if ledger.unresolved then ledger
    else { sends := ledger.sends + 1, unresolved := true }
  | .responseUnknown => ledger
  | .settleCost => ledger
  | .executionResolved => { ledger with unresolved := false }

inductive UnresolvedEvent where
  | request (validExactCache : Bool)
  | responseUnknown
  | settleCost

def unresolvedEvent : UnresolvedEvent → Event
  | .request cache => .request cache
  | .responseUnknown => .responseUnknown
  | .settleCost => .settleCost

def runUnresolved (ledger : Ledger) : List UnresolvedEvent → Ledger
  | [] => ledger
  | event :: events => runUnresolved (step ledger (unresolvedEvent event)) events

theorem exactCache_no_new_send (ledger : Ledger) :
    step ledger (.request true) = ledger := by
  simp [step]

theorem unresolved_request_no_new_send (ledger : Ledger) (cache : Bool)
    (pending : ledger.unresolved = true) :
    step ledger (.request cache) = ledger := by
  simp [step, pending]

theorem unresolved_event_preserves_ledger (ledger : Ledger) (event : UnresolvedEvent)
    (pending : ledger.unresolved = true) :
    step ledger (unresolvedEvent event) = ledger := by
  cases event <;> simp [unresolvedEvent, step, pending]

theorem unresolved_trace_cannot_resend :
    ∀ (events : List UnresolvedEvent) (ledger : Ledger), ledger.unresolved = true →
      runUnresolved ledger events = ledger
  | [], _, _ => rfl
  | event :: events, ledger, pending =>
    (congrArg (fun current => runUnresolved current events)
      (unresolved_event_preserves_ledger ledger event pending)).trans
      (unresolved_trace_cannot_resend events ledger pending)

theorem execution_resolution_enables_one_send (ledger : Ledger) :
    step (step ledger .executionResolved) (.request false) =
      { sends := ledger.sends + 1, unresolved := true } := by
  simp [step]

theorem admission_records_pending (ledger : Ledger) (clear : ledger.unresolved = false) :
    (step ledger (.request false)).unresolved = true ∧
      (step ledger (.request false)).sends = ledger.sends + 1 := by
  simp [step, clear]

end ManiMind.RequestAdmission
