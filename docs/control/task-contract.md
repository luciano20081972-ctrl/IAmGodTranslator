# Control task contract — template

Create a per-task copy in a suitable durable issue, PR or project record. Do not mistake this template for authorization.

TASK ID:
PURPOSE:
REPOSITORY:
BASE BRANCH + EXACT SHA:
RISK TIER (R0-R5):
EXPLICIT OWNER AUTHORIZATION REFERENCE (if required):
NONBINDING EFFORT ESTIMATE:
EXPECTED VERIFIED GATE/PERCENTAGE IMPROVEMENT (or UNKNOWN):

IN SCOPE:
OUT OF SCOPE / DO NOT CHANGE:
PROJECT-SPECIFIC REQUIREMENTS:
ACCEPTANCE GATES (each observable and independently checkable):
1.
2.
3. Negative/adversarial failure case:

REQUIRED EVIDENCE (command, CI job, artifact SHA, environment):
STOP OR ESCALATE IF (scope, auth, trust, repeat failure, secrets, system access):
ROLLBACK / REVERSAL:
HANDOFF TARGET:

Workflow: implement on isolated branch; independently verify exact head; owner decides separately on R3 merge and R4 deployment. Never silently relax acceptance gates.
